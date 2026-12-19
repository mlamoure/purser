"""A position's history, recorded in one pass (issue #811, decision 170).

An import that knows what an account held on every day the count changed
(a Quicken for Mac data file) records it through the manual-holdings model:
``set_quantity`` events ("I hold N as of D", what ``record_position``
writes), and a ``split`` event where the source says the count changed
because of one. Shares the source says came or went with no cash (Quicken's
Shares Added and Shares Removed) are their own event before the day's count
(#1344): a ``buy`` with ``funded_from`` ``none`` or a ``transfer_out``, so
performance counts them as money added or taken out (decision 343). Nothing
here is a trade: no price, no cost basis, no cash, no lot.

``plan`` is read-only and decides, against the events the position already
has, which steps still need an event; ``apply`` writes exactly those, so the
same history again plans nothing and writes nothing. The events of a position
are inserted together with ``origin`` ``import`` and then checked once, as
every position write is checked after it (the timeline, the lots, the
overlap rule), and audited once (``position.import``). The projection is the
caller's, once, after the last write.

An account whose holdings come from the feed takes such a history only for
the days before the feed's first snapshot (the caller cuts the steps there
and projects with ``before_feed``): the events are then what a manual account
switched to the feed keeps, read-only history.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import audit, events
from purser.core import holdings as core
from purser.decimals import plain
from purser.holdings import projection, service
from purser.models import Account, ApiToken, Position, PositionEvent

# Simulated events sort after every stored one of their day.
_LATER = datetime(9000, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Step:
    """What a position holds at the end of ``on``. ``split`` is a split that
    took effect that day, as whole numbers (new shares, old shares);
    ``in_kind`` the shares that arrived (+) or left (-) that day with no
    cash, applied before the day's count."""

    on: date
    quantity: Decimal
    split: tuple[int, int] | None = None
    in_kind: Decimal = Decimal(0)


@dataclass(frozen=True)
class Write:
    on: date
    kind: str  # core.SET_QUANTITY | core.SPLIT | core.BUY | core.TRANSFER_OUT
    quantity: Decimal
    split: tuple[int, int] | None = None
    # A reversal of a stored import event (its kind and quantity mirrored).
    reverses: uuid.UUID | None = None


@dataclass
class SymbolPlan:
    """What one symbol's history needs on one account. ``conflict`` says why
    nothing of it can be recorded; ``already`` counts the steps the position
    shows as given; ``folded_splits`` the splits recorded as a new share
    count instead of a split event."""

    symbol: str
    name: str | None
    position: Position | None
    writes: list[Write] = field(default_factory=list)
    already: int = 0
    folded_splits: int = 0
    conflict: str | None = None

    @property
    def splits(self) -> int:
        return sum(1 for w in self.writes if w.kind == core.SPLIT)

    @property
    def in_kind(self) -> int:
        return sum(
            1 for w in self.writes if w.kind in (core.BUY, core.TRANSFER_OUT) and w.reverses is None
        )

    @property
    def reversed(self) -> int:
        return sum(1 for w in self.writes if w.reverses is not None)


def _timeline(facts: Sequence[core.Event]) -> core.Timeline:
    return core.Timeline(core.quantity_timeline(facts))


def plan(
    session: Session,
    account: Account | None,
    symbol: str,
    name: str | None,
    steps: Sequence[Step],
) -> SymbolPlan:
    """The events ``steps`` (oldest first) still need on ``account``'s
    position in ``symbol``. ``account`` None is an account not created yet:
    every step is a write. Read-only."""
    out = SymbolPlan(symbol=symbol, name=name, position=None)
    facts: list[core.Event] = []
    # What an import already recorded and still stands, by day: its in-kind
    # events and its counts.
    moved: dict[date, list[core.Event]] = {}
    counts: dict[date, list[core.Event]] = {}
    if account is not None:
        positions = list(
            session.execute(
                select(Position).where(Position.account_id == account.id, Position.symbol == symbol)
            ).scalars()
        )
        live = [p for p in positions if p.closed_at is None]
        if positions and not live:
            out.conflict = (
                f"{symbol} has a closed position on {account.path}; reopen it to change its history"
            )
            return out
        if live:
            out.position = live[0]
            rows = projection.position_events(session, [live[0].id]).get(live[0].id, [])
            facts = [projection.event_fact(r) for r in rows]
            in_kind = {
                r.id
                for r in rows
                if r.origin == "import" and (r.kind == core.TRANSFER_OUT or r.funded_from == "none")
            }
            recounts = {r.id for r in rows if r.origin == "import" and r.kind == core.SET_QUANTITY}
            for e in core.effective_events(facts):
                if e.id in in_kind:
                    moved.setdefault(e.occurred_on, []).append(e)
                elif e.id in recounts:
                    counts.setdefault(e.occurred_on, []).append(e)
    made = 0

    def reverse(event: core.Event) -> None:
        """Take a stored import event out (its reversal), so what is written
        in its place goes in the day's order."""
        nonlocal made
        made += 1
        facts.append(
            replace(
                event,
                id=uuid.uuid4(),
                created_at=_LATER + timedelta(microseconds=made),
                reverses_id=event.id,
            )
        )
        out.writes.append(Write(event.occurred_on, event.kind, event.quantity, reverses=event.id))

    def simulate(step: Step, kind: str, quantity: Decimal = Decimal(0)) -> None:
        nonlocal made
        made += 1
        facts.append(
            core.Event(
                id=uuid.uuid4(),
                occurred_on=step.on,
                created_at=_LATER + timedelta(microseconds=made),
                kind=kind,
                quantity=step.quantity if kind == core.SET_QUANTITY else quantity,
                split=step.split if kind == core.SPLIT else None,
            )
        )

    try:
        for step in steps:
            if step.split is not None:
                standing = [
                    e
                    for e in core.effective_events(facts)
                    if e.kind == core.SPLIT and e.occurred_on == step.on
                ]
                if not any(e.split == step.split for e in standing):
                    held = _timeline(facts).quantity_on(step.on - timedelta(days=1))
                    if held > 0 and not standing:
                        simulate(step, core.SPLIT)
                        out.writes.append(Write(step.on, core.SPLIT, Decimal(0), step.split))
                    else:
                        out.folded_splits += 1
            wrote = False
            wanted = (
                (core.BUY if step.in_kind > 0 else core.TRANSFER_OUT, abs(step.in_kind))
                if step.in_kind
                else None
            )
            standing = moved.pop(step.on, [])
            # A stored in-kind event the file no longer gives goes.
            for e in standing:
                if (e.kind, e.quantity) != wanted:
                    reverse(e)
            if wanted is not None and not any((e.kind, e.quantity) == wanted for e in standing):
                # A count an import stored that day goes first, so the
                # in-kind event takes its place before the day's count.
                for e in counts.pop(step.on, []):
                    reverse(e)
                simulate(step, *wanted)
                out.writes.append(Write(step.on, *wanted))
                wrote = True
            if _timeline(facts).quantity_on(step.on) == step.quantity:
                out.already += not wrote  # a step its in-kind event gives is no repeat
                continue
            simulate(step, core.SET_QUANTITY)
            out.writes.append(Write(step.on, core.SET_QUANTITY, step.quantity))
        _timeline(facts)  # a later event of the position must still hold
    except core.NegativeQuantity as exc:
        out.writes = []
        out.conflict = (
            f"{symbol}: with this history the position would hold {exc.quantity:f} shares on "
            f"{exc.on.isoformat()}, because of an event recorded after it; reverse that event "
            "first"
        )
    except core.OutOfRange as exc:
        out.writes = []
        out.conflict = f"{symbol}: {exc}"
    if out.writes and account is not None and account.closed_at is not None:
        out.writes = []
        out.conflict = f"{account.path} is closed; reopen it to change {symbol}'s history"
    return out


def apply(
    session: Session,
    account: Account,
    plans: Sequence[SymbolPlan],
    *,
    token: ApiToken | None,
    today: date,
    source_note: str,
) -> date | None:
    """Write the events of ``plans`` on ``account`` (the caller holds its
    lock and planned under it). Returns the earliest date written, None when
    nothing was: the caller projects from there.

    A position's events are inserted together (``origin`` ``import``), then
    checked once the way every position write is checked after it
    (``service._check_timeline``: no day below zero, its lots still covered;
    ``service._check_no_overlap``), so a history of thousands of days costs a
    few statements per position, not per day. One ``position.import`` audit
    row and one ``position.updated`` event (``change`` ``imported``) per
    position say what was recorded; the events themselves are in
    ``position_events``."""
    first: date | None = None
    for item in plans:
        if item.conflict is not None or not item.writes:
            continue
        position = item.position
        if position is None:
            position = service._new_position(
                session,
                account,
                symbol=item.symbol,
                name=item.name,
                opened_on=item.writes[0].on,
                token=token,
            )
            item.position = position

        # The in-kind events first, in a statement of their own: each takes
        # its day's slot before the day's count (clock_timestamp() orders
        # the rows of one transaction; one statement could stamp two alike).
        # Reversals of stored import events go with them (a reversal takes
        # its event out whatever its slot).
        def leads(w: Write) -> bool:
            return w.reverses is not None or w.kind in (core.BUY, core.TRANSFER_OUT)

        for batch in (
            [w for w in item.writes if leads(w)],
            [w for w in item.writes if not leads(w)],
        ):
            session.add_all(
                [
                    PositionEvent(
                        position_id=position.id,
                        occurred_on=write.on,
                        kind=write.kind,
                        quantity=write.quantity,
                        origin="import",
                        source_note=source_note,
                        actor_token_id=token.id if token else None,
                        funded_from="none" if write.kind == core.BUY else None,
                        reverses_id=write.reverses,
                        split_numerator=write.split[0] if write.split is not None else None,
                        split_denominator=write.split[1] if write.split is not None else None,
                    )
                    for write in batch
                ]
            )
            session.flush()
        earliest = min(write.on for write in item.writes)
        latest = max(write.on for write in item.writes)
        if earliest < position.opened_on:
            position.opened_on = earliest  # the earliest event date
        session.flush()
        timeline = service._check_timeline(session, position)
        service._check_no_overlap(session, account, position, today=today)
        held = timeline.quantity_on(today)
        audit.record(
            session,
            actor_token_id=token.id if token else None,
            action="position.import",
            entity_type="position",
            entity_id=position.id,
            after={
                "account_id": str(account.id),
                "symbol": position.symbol,
                "events": len(item.writes),
                "quantities": sum(
                    1 for w in item.writes if w.kind == core.SET_QUANTITY and w.reverses is None
                ),
                "splits": item.splits,
                "in_kind": item.in_kind,
                "reversed": item.reversed,
                "first": earliest.isoformat(),
                "last": latest.isoformat(),
                "origin": "import",
                "source_note": source_note,
                "quantity_held": plain(held),
            },
        )
        events.emit(
            session,
            type_="position.updated",
            entity_type="position",
            entity_id=position.id,
            payload=service._event_payload(
                account,
                position,
                change="imported",
                events=len(item.writes),
                first=earliest.isoformat(),
                last=latest.isoformat(),
                quantity_held=plain(held),
            ),
        )
        if first is None or earliest < first:
            first = earliest
    return first
