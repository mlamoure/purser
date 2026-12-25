"""Two bills competing for one bank row (#1133, decision 214).

Two bills are due on one account on the same day and only one bill's bank row
has posted. A bill that holds no live match takes its best row only when no
other open bill without a live match has the better claim to it: one that
scores the row higher, or the same with an earlier (date, id), and whose
rejection memory does not name the row. Among occurrences of one schedule the
earlier one has the row. A bill that stands back takes nothing that pass (not
its next row) and stays due. Found by synthetic cases: a wrong outcome, not a
guard.

Bills are decided in a set order inside a session (``_pass_in``) so no test
relies on the order the database returns rows in. Synthetic data only; dates
from the pinned clock (#533); money is Decimal (guardrail 1).
"""

import itertools
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from purser import db, due_entries, ledger, matching
from purser.core import ledger as core
from purser.models import Match, Transaction
from tests.conftest import reset_db, today
from tests.test_matching_concurrency import BILLS, CHECKING, Bills, _token

Live = set[tuple[uuid.UUID, uuid.UUID, str]]


def _session() -> Session:
    return db.get_sessionmaker()()


def _bill(amount: str, payee: str, days: int = 0) -> uuid.UUID:
    """A one-time scheduled bill: the occurrence the scored path decides, and
    decision 214's subject. (A row no schedule made is not scored and neither
    stands back nor outranks, decision 222: ``tests/test_entry_matching.py``.)"""
    from purser import schedules

    with _session() as session:
        schedule = schedules.create_schedule(
            session,
            account_ref=CHECKING,
            rrule=None,
            once=True,
            dtstart=today() + timedelta(days=days),
            amount_type="fixed",
            amount=Decimal(amount),
            payee_name=payee,
            category_path=BILLS,
            token=None,
        )
        assert isinstance(schedule, schedules.Schedule)
        session.commit()
        bill: uuid.UUID = session.execute(
            select(Transaction.id).where(
                Transaction.schedule_id == schedule.id, due_entries.open_clause()
            )
        ).scalar_one()
        return bill


def _bank(
    amount: str,
    payee: str,
    days: int = 0,
    *,
    on: date | None = None,
    account: str = CHECKING,
    category: str = BILLS,
) -> uuid.UUID:
    with _session() as session:
        tx = ledger.create_flat_transaction(
            session,
            account_ref=account,
            category_ref=category,
            amount=Decimal(amount),
            date=(on or today()) + timedelta(days=days),
            payee_name=payee,
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
            content_hash=f"two-bills-{uuid.uuid4().hex}",
        )
        session.commit()
        return tx.id


def _live(session: Session) -> Live:
    return {
        (m.expected_id, m.posted_id, m.state)
        for m in session.execute(
            select(Match).where(Match.state.in_(matching.LIVE_MATCH_STATES))
        ).scalars()
    }


def _pass_in(session: Session, order: list[uuid.UUID]) -> None:
    """One matching pass deciding the open bills in ``order``: what
    ``run_matching`` does, with the order set by the test."""
    claimed = ledger.trade_cash_lineage_set(session)
    matching.withdraw_held_proposals(session, actor_token_id=None)
    for bill in order:
        expected = session.get(Transaction, bill)
        if expected is not None and due_entries.is_open(expected):
            matching._match_expected(session, matching._load_tx(session, bill), claimed=claimed)
    session.flush()


def _settle(session: Session, order: list[uuid.UUID]) -> Live:
    """Passes in ``order`` until one changes nothing; the live matches then."""
    for _ in range(10):
        before = _live(session)
        _pass_in(session, order)
        if _live(session) == before:
            return before
    raise AssertionError("the passes never settled")


def _end_state(order: list[uuid.UUID], *, until_settled: bool = False) -> Live:
    """The live matches after one pass in ``order`` (or after passes until one
    changes nothing), rolled back."""
    with _session() as session:
        if until_settled:
            state = _settle(session, order)
        else:
            _pass_in(session, order)
            state = _live(session)
        session.rollback()
    return state


def _commit_pass(order: list[uuid.UUID]) -> None:
    with _session() as session:
        _pass_in(session, order)
        session.commit()


# --------------------------------------------------------------------------
# The issue's two bills
# --------------------------------------------------------------------------


@pytest.mark.parametrize("gas_first", [True, False])
def test_the_bill_the_row_belongs_to_takes_it_in_either_order(
    clean_db: None, gas_first: bool
) -> None:
    """A gas bill (45.00) and a streaming bill (15.99) due the same day; only
    the 15.99 row has posted. The streaming bill settles with it and the gas
    bill stays due with no card, whichever bill the pass meets first."""
    Bills()
    gas = _bill("-45.00", "Example Gas")
    streaming = _bill("-15.99", "Example Streaming")
    row = _bank("-15.99", "Example Streaming")
    order = [gas, streaming] if gas_first else [streaming, gas]
    assert _end_state(order) == {(streaming, row, "confirmed")}


def test_the_stood_back_bill_takes_its_own_row_when_it_arrives(clean_db: None) -> None:
    Bills()
    gas = _bill("-45.00", "Example Gas")
    streaming = _bill("-15.99", "Example Streaming")
    row = _bank("-15.99", "Example Streaming")
    _commit_pass([gas, streaming])
    gas_row = _bank("-47.12", "Example Gas")
    _commit_pass([gas, streaming])
    with _session() as session:
        live = _live(session)
    assert (streaming, row, "confirmed") in live
    assert {p for e, p, _ in live if e == gas} == {gas_row}


def test_a_card_on_another_bill_s_row_is_withdrawn_and_the_right_bill_takes_it(
    clean_db: None,
) -> None:
    """A machine's card on a row the bill neither matches nor would be
    suggested for (an earlier matcher's, or a criterion changed since) is
    withdrawn, and the bill the row belongs to takes it, in either order."""
    Bills()
    gas = _bill("-45.00", "Example Gas")
    streaming = _bill("-15.99", "Example Streaming")
    row = _bank("-15.99", "Example Streaming")
    with _session() as session:
        matching.propose_pair(
            session,
            expected=matching._load_tx(session, gas),
            posted=matching._load_tx(session, row),
            reason="ambiguous",
            actor_token_id=None,
            via="test",
        )
        session.commit()
    for order in ([gas, streaming], [streaming, gas]):
        assert _end_state(order, until_settled=True) == {(streaming, row, "confirmed")}, order


def test_a_competitor_that_rejected_the_row_does_not_outrank(clean_db: None) -> None:
    """The streaming bill's person rejected the row for it: the streaming
    bill is no claim on the row, so the other bill from that payee, at
    another amount, is not held back by it."""
    bills = Bills()
    lower = _bill("-14.99", "Example Streaming")
    streaming = _bill("-15.99", "Example Streaming")
    row = _bank("-15.99", "Example Streaming")
    with _session() as session:
        proposal = matching.propose_pair(
            session,
            expected=matching._load_tx(session, streaming),
            posted=matching._load_tx(session, row),
            reason="estimate",
            actor_token_id=None,
            via="test",
        ).id
        matching.reject_match(session, match_id=proposal, token=_token(session, bills.token_id))
        session.commit()
    for order in ([lower, streaming], [streaming, lower]):
        state = _end_state(order)
        assert {(e, p) for e, p, _ in state} == {(lower, row)}, order


@pytest.mark.parametrize("first_decided_first", [True, False])
def test_a_bill_that_rejected_the_row_makes_no_other_bill_ambiguous(
    clean_db: None, first_decided_first: bool
) -> None:
    """Two bills score one bank row the same, so the pass asks which one it
    paid. A person says it is not the first one's: the question is answered,
    and the second bill settles with the row (#1609)."""
    bills = Bills()
    first = _bill("-15.99", "Example Streaming")
    second = _bill("-15.99", "Example Streaming")
    row = _bank("-15.99", "Example Streaming")
    order = [first, second] if first_decided_first else [second, first]
    assert {state for _, _, state in _end_state(order)} == {"proposed"}
    with _session() as session:
        proposal = matching.propose_pair(
            session,
            expected=matching._load_tx(session, first),
            posted=matching._load_tx(session, row),
            reason="ambiguous",
            actor_token_id=None,
            via="test",
        ).id
        matching.reject_match(session, match_id=proposal, token=_token(session, bills.token_id))
        session.commit()
    assert _end_state(order) == {(second, row, "confirmed")}


@pytest.mark.parametrize("lower_first", [True, False])
def test_a_bill_holding_a_match_elsewhere_is_no_competitor(
    clean_db: None, lower_first: bool
) -> None:
    """The streaming bill holds a proposal a person sent back to review, on a
    streaming charge three days late, so it will not move; a second
    streaming charge posts on the day. The streaming bill is no claim on it,
    so another bill from that payee takes it, as an ``ambiguous`` card (it
    meets every criterion of the streaming bill), whichever is decided first."""
    Bills()
    lower = _bill("-14.99", "Example Streaming")
    streaming = _bill("-15.99", "Example Streaming")
    late = _bank("-15.99", "Example Streaming", 3)
    with _session() as session:
        matching.propose_pair(
            session,
            expected=matching._load_tx(session, streaming),
            posted=matching._load_tx(session, late),
            reason="returned",
            actor_token_id=None,
            via="test",
        )
        session.commit()
    on_day = _bank("-15.99", "Example Streaming")
    _commit_pass([lower, streaming] if lower_first else [streaming, lower])
    with _session() as session:
        assert _live(session) == {(streaming, late, "proposed"), (lower, on_day, "proposed")}
        (reason,) = session.execute(
            select(Match.review_reason).where(Match.expected_id == lower)
        ).scalars()
    assert reason == "ambiguous"


def test_a_bill_holding_a_machine_proposal_is_decided_first(clean_db: None) -> None:
    """Under Recommend the streaming bill waits on the matcher's proposal of a
    charge five days late; another bill from that payee is due the day before,
    so by date alone it would be decided first. A second streaming charge posts on the
    day: the pass decides the holder first, #1136 moves it to the on-day
    charge, and the other bill has nothing (run through ``run_matching``)."""
    from purser import appsettings

    Bills()
    with _session() as session:
        appsettings.set_values(session, {"auto_match": "recommend"}, actor_token_id=None)
        session.commit()
    lower = _bill("-14.99", "Example Streaming", -1)
    streaming = _bill("-15.99", "Example Streaming")
    late = _bank("-15.99", "Example Streaming", 5)
    with _session() as session:
        matching.run_matching(session)
        session.commit()
        assert _live(session) == {(streaming, late, "proposed")}
    on_day = _bank("-15.99", "Example Streaming")
    with _session() as session:
        matching.run_matching(session)
        session.commit()
        assert {(e, p) for e, p, _ in _live(session)} == {(streaming, on_day)}
        bill = session.get(Transaction, lower)
        assert bill is not None and bill.status == "pending"


# --------------------------------------------------------------------------
# Occurrences of one schedule: the earlier one has the row
# --------------------------------------------------------------------------


@pytest.mark.parametrize("earlier_first", [True, False])
def test_a_late_weekly_payment_settles_its_own_week(
    admin_client: TestClient, earlier_first: bool
) -> None:
    """A weekly 200.00 payment made four days late scores higher for next
    week's occurrence than for its own; the earlier open occurrence has it."""
    for path, body in (
        ("/accounts", {"name": "Checking", "type": "checking", "path": CHECKING}),
        ("/categories", {"name": "Bills", "type": "category_expense", "path": BILLS}),
    ):
        assert admin_client.post(path, json=body).status_code == 201
    resp = admin_client.post(
        "/schedules",
        json={
            "account": CHECKING,
            "category": BILLS,
            "rrule": "FREQ=WEEKLY",
            "dtstart": today().isoformat(),
            "amount": "-200.00",
            "payee": "Example Daycare",
        },
    )
    assert resp.status_code == 201, resp.text
    instances = admin_client.get(f"/schedules/{resp.json()['id']}").json()["instances"]
    first, second = (uuid.UUID(i["transaction_id"]) for i in instances[:2])
    row = _bank("-200.00", "Example Daycare", 4, on=date.fromisoformat(instances[0]["date"]))
    order = [first, second] if earlier_first else [second, first]
    state = _end_state(order)
    assert {(e, p) for e, p, _ in state} == {(first, row)}, state


# --------------------------------------------------------------------------
# Chains and #1136's counter-examples
# --------------------------------------------------------------------------


def test_a_chain_of_three_cards_ends_right_in_every_order(clean_db: None) -> None:
    """Three bills of one card issuer due the same day (350.00, 300.00,
    260.00); rows of 350.00 on the day and 300.00 two days later. After
    passes until nothing changes, in every order: 350 on its row, 300 on its
    row, 260 still due."""
    Bills()
    bills = [_bill(a, "Example Card Co") for a in ("-350.00", "-300.00", "-260.00")]
    r350 = _bank("-350.00", "Example Card Co")
    r300 = _bank("-300.00", "Example Card Co", 2)
    for order in itertools.permutations(bills):
        state = _end_state(list(order), until_settled=True)
        assert {(e, p) for e, p, _ in state} == {(bills[0], r350), (bills[1], r300)}, order


def test_two_bills_from_one_payee_keep_their_rows_in_every_order(clean_db: None) -> None:
    """#1136's counter-example: 500.00 and 240.00 bills from one payee; rows
    of 500.00 (two days late) and 250.00 (on the day) end on their own bills
    in every arrival order and every processing order."""
    rows = {"500": ("-500.00", 2), "250": ("-250.00", 0)}
    ends = set()
    for arrival, first in itertools.product(itertools.permutations(rows), ("big", "small")):
        reset_db(db.get_engine())
        Bills()
        named = {"big": _bill("-500.00", "Broker"), "small": _bill("-240.00", "Broker")}
        order = [named[first], *(v for k, v in named.items() if k != first)]
        ids: dict[str, uuid.UUID] = {}
        for name in arrival:
            amount, days = rows[name]
            ids[name] = _bank(amount, "Broker Buy", days)
            _commit_pass(order)
        names = {**{v: k for k, v in named.items()}, ids["500"]: "500", ids["250"]: "250"}
        ends.add(frozenset((names[e], names[p]) for e, p, _ in _end_state(order)))
    assert ends == {frozenset({("big", "500"), ("small", "250")})}


# --------------------------------------------------------------------------
# Property: the processing order never decides; one live match per bill and
# per bank row; the passes settle
# --------------------------------------------------------------------------

# Every payee shares the token "example", so every bill is viable for every
# row: a stress test of competing bills, not a realistic ledger.
BILL = st.tuples(
    st.sampled_from(["-45.00", "-15.99", "-20.00", "-16.50"]),
    st.sampled_from(["Example Gas", "Example Streaming", "Example Water"]),
    st.integers(0, 1),
)
ROW = st.tuples(
    st.sampled_from(["-45.00", "-15.99", "-20.00", "-16.50", "-44.10"]),
    st.sampled_from(["Example Gas", "Example Streaming", "Example Water", "Example Store"]),
    st.integers(-1, 2),
)


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    bills=st.lists(BILL, min_size=2, max_size=3),
    rows=st.lists(ROW, min_size=1, max_size=3),
)
def test_the_processing_order_never_decides(
    migrated_engine: Engine,
    bills: list[tuple[str, str, int]],
    rows: list[tuple[str, str, int]],
) -> None:
    reset_db(migrated_engine)
    Bills()
    bill_ids = [_bill(*bill) for bill in bills]
    for row in rows:
        _bank(*row)
    ends = {
        frozenset(_end_state(list(order), until_settled=True))
        for order in itertools.permutations(bill_ids)
    }
    assert len(ends) == 1, ends
    (end,) = ends
    assert len({e for e, _, _ in end}) == len(end)
    assert len({p for _, p, _ in end}) == len(end)
