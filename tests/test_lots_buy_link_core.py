"""The pure rules behind a buy that links a captured lot (issue #639,
decision 167): the absorption test equals its definition (the count from
the lot's first day on is the same with and without the buy), and a linked
buy dated on its capture's day is ordered ahead of the capture's recount.
No database; synthetic values."""

import uuid
from datetime import date, timedelta
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from purser.core import holdings as core
from tests.conftest import now, today


def _start() -> date:
    """The first day of the synthetic history: the pinned clock's (#533)."""
    return today() - timedelta(days=40)


def _event(kind: str, day: int, quantity: str, n: int, **kw: object) -> core.Event:
    return core.Event(
        id=uuid.UUID(int=n + 1),
        occurred_on=_start() + timedelta(days=day),
        created_at=now() + timedelta(seconds=n),
        kind=kind,
        quantity=Decimal(quantity),
        **kw,  # type: ignore[arg-type]
    )


_step = st.one_of(
    st.tuples(
        st.just(core.SET_QUANTITY), st.integers(0, 20), st.integers(0, 50).map(str), st.none()
    ),
    st.tuples(st.just(core.BUY), st.integers(0, 20), st.integers(1, 9).map(str), st.none()),
    st.tuples(st.just(core.SPLIT), st.integers(1, 20), st.just("0"), st.sampled_from([(2, 1)])),
)


@settings(max_examples=300, deadline=None)
@given(
    steps=st.lists(_step, max_size=10),
    buy_day=st.integers(0, 20),
    counts_from=st.integers(0, 20),
    position=st.integers(0, 10),
)
def test_unabsorbed_is_the_count_comparison(
    steps: list, buy_day: int, counts_from: int, position: int
) -> None:
    """For any history, ``unabsorbed`` flags the linked buy exactly when the
    share count on some day from its lot's first day on differs with and
    without it, and names the first such day."""
    events = [
        _event(kind, day, quantity, n, **({"split": ratio} if ratio else {}))
        for n, (kind, day, quantity, ratio) in enumerate(steps)
    ]
    linked = _event(
        core.BUY,
        buy_day,
        "3",
        100,
        absorbed_by=_start() + timedelta(days=counts_from),
    )
    # Recorded somewhere in the sequence: before some events, after others.
    with_buy = [*events[:position], linked, *events[position:]]
    with_buy = [
        core.Event(**{**e.__dict__, "created_at": now() + timedelta(seconds=i)})
        for i, e in enumerate(with_buy)
    ]
    linked = next(e for e in with_buy if e.id == linked.id)
    without = [e for e in with_buy if e.id != linked.id]
    on = core.Timeline(core.quantity_timeline(with_buy))
    off = core.Timeline(core.quantity_timeline(without))
    assert linked.absorbed_by is not None
    days = sorted(
        {linked.absorbed_by}
        | {p.on for p in on.points if p.on >= linked.absorbed_by}
        | {p.on for p in off.points if p.on >= linked.absorbed_by}
    )
    first = next((d for d in days if on.quantity_on(d) != off.quantity_on(d)), None)
    found = core.unabsorbed(with_buy)
    if first is None:
        assert found is None
    else:
        assert found is not None and found[0].id == linked.id and found[1] == first


def test_a_linked_buy_on_its_capture_day_goes_first_in_that_day() -> None:
    """Every count of the capture day already holds the purchase: a count
    recorded before the capture (#639 review) as well as the capture's own
    recount, so the linked buy goes first in that day, after a split."""
    day = _start()
    counted = core.Event(
        id=uuid.UUID(int=1),
        occurred_on=day,
        created_at=now(),
        kind=core.SET_QUANTITY,
        quantity=Decimal("14"),
    )
    split = core.Event(
        id=uuid.UUID(int=2),
        occurred_on=day,
        created_at=now() + timedelta(seconds=1),
        kind=core.SPLIT,
        quantity=Decimal(0),
        split=(2, 1),
    )
    buy = core.Event(
        id=uuid.UUID(int=3),
        occurred_on=day,
        created_at=now() + timedelta(days=3),  # recorded days later
        kind=core.BUY,
        quantity=Decimal("4"),
        links_lot=uuid.UUID(int=99),
        absorbed_by=day,
    )
    order = [e.id for e in core.effective_events([counted, split, buy])]
    assert order == [split.id, buy.id, counted.id]
    timeline = core.Timeline(core.quantity_timeline([counted, buy]))
    assert timeline.quantity_on(day) == 14
    assert core.unabsorbed([counted, buy]) is None
    # A buy that is not linked keeps its own slot, last, and counts twice.
    plain = core.Event(**{**buy.__dict__, "links_lot": None, "absorbed_by": None})
    assert core.Timeline(core.quantity_timeline([counted, plain])).quantity_on(day) == 18
