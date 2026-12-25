"""A better bank row replaces an untouched machine proposal (#1136, decision 213).

An expected row with an open proposal the matcher made, which no person has
acted on, is not held by it when a bank row that scores higher arrives later:
the pass withdraws the old proposal (its bank row is free again, and it is no
rejection) and proposes the better pair, or settles it when it is certain and
the household's option is "on its own". A proposal a person sent back to
review, or put back by undoing a rejection, stays; so does a confirmed match;
and a row that scores the same or lower replaces nothing.

The example: a monthly contribution of exactly 100.00 from checking to a
broker. A 130.00 P2P payment to the broker three days before the occurrence is
suggested (its text agrees, its amount does not); the 104.00 "BROKER BUY" row
on the occurrence's day is suggested too, and scores clearly higher. Most
tests use a flat schedule, whose proposals get their cards at once; the
issue's own shape, a transfer to a retirement account (a held transfer leg's
card waits for the other side, decision 65), has a test of its own.

Synthetic data only; dates from the pinned clock (#533); money is Decimal
strings (guardrail 1).
"""

import uuid
from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from purser import db, ledger, matching
from purser.core import matching as core_matching
from purser.ledger import LedgerError
from purser.models import AuditLog, Match, Transaction
from tests.conftest import ADMIN_SETUP, reset_db, today
from tests.test_matching import _imported
from tests.test_matching_concurrency import Bills, _race, _session, _token

CHECKING = "assets.checking"
CATEGORY = "expenses.contributions"
PAYEE = "Broker"
P2P = ("-130.00", -3, "ZELLE TO BROKER")  # amount, days from the slot, payee
BROKER = ("-104.00", 0, "BROKER BUY")


def _setup(client: TestClient) -> None:
    resp = client.post("/accounts", json={"name": "Checking", "type": "checking", "path": CHECKING})
    assert resp.status_code == 201, resp.text
    resp = client.post(
        "/categories",
        json={"name": "Contributions", "type": "category_expense", "path": CATEGORY},
    )
    assert resp.status_code == 201, resp.text


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    _setup(admin_client)


def _schedule(client: TestClient, **fields: Any) -> tuple[str, date]:
    """The monthly contribution, a fixed amount; returns its first
    occurrence's expected row and slot date."""
    body: dict[str, Any] = {
        "account": CHECKING,
        "category": CATEGORY,
        "rrule": "FREQ=MONTHLY",
        "dtstart": today().isoformat(),
        "amount_type": "fixed",
        "amount": "-100.00",
        "payee": PAYEE,
        **fields,
    }
    resp = client.post("/schedules", json=body)
    assert resp.status_code == 201, resp.text
    instance = client.get(f"/schedules/{resp.json()['id']}").json()["instances"][0]
    return str(instance["transaction_id"]), date.fromisoformat(instance["date"])


def _row(
    client: TestClient,
    engine: Engine,
    slot: date,
    row: tuple[str, int, str],
    *,
    transaction_id: uuid.UUID | None = None,
) -> str:
    amount, days, payee = row
    return _imported(
        client,
        engine,
        CHECKING,
        amount,
        slot + timedelta(days=days),
        payee=payee,
        transaction_id=transaction_id,
    )


def _run(client: TestClient) -> dict[str, int]:
    resp = client.post("/matching/run")
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _live(engine: Engine) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [
            dict(row._mapping)
            for row in conn.execute(
                text(
                    "SELECT id::text, expected_id::text, posted_id::text, state, review_reason"
                    " FROM matches WHERE state IN ('proposed', 'confirmed') ORDER BY created_at"
                )
            ).all()
        ]


def _live_in(session: Session) -> list[dict[str, Any]]:
    """``_live`` read inside an uncommitted session."""
    return [
        {"expected_id": str(m.expected_id), "posted_id": str(m.posted_id), "state": m.state}
        for m in session.execute(
            select(Match).where(Match.state.in_(matching.LIVE_MATCH_STATES))
        ).scalars()
    ]


def _cards(client: TestClient, status: str = "open") -> list[dict[str, Any]]:
    resp = client.get("/suggestions", params={"kind": "match", "status": status})
    assert resp.status_code == 200, resp.text
    return list(resp.json())


def _snapshot(engine: Engine) -> tuple[list[Any], list[Any]]:
    """Every match and every match card, for "a second pass changes nothing"."""
    with engine.connect() as conn:
        matches = [
            tuple(r)
            for r in conn.execute(
                text(
                    "SELECT id, expected_id, posted_id, state, review_reason, score"
                    " FROM matches ORDER BY id"
                )
            ).all()
        ]
        cards = [
            tuple(r)
            for r in conn.execute(
                text(
                    "SELECT id, fingerprint, status FROM suggestions WHERE kind = 'match'"
                    " ORDER BY id"
                )
            ).all()
        ]
    return matches, cards


def _rejection_memory(expected_id: str) -> set[uuid.UUID]:
    from purser import suggestions

    with db.get_sessionmaker()() as session:
        expected = session.get(Transaction, uuid.UUID(expected_id))
        assert expected is not None
        return suggestions.rejected_bank_rows(session, expected)


# --------------------------------------------------------------------------
# The issue's example, every arrival order
# --------------------------------------------------------------------------


def test_the_example_is_two_suggestions_one_clearly_better(
    seeded: None, client: TestClient
) -> None:
    """Pins the synthetic example: both rows are suggestions, and the later
    one is well ahead (not ambiguous)."""
    expected_id, slot = _schedule(client)
    engine = db.get_engine()
    p2p = _row(client, engine, slot, P2P)
    broker = _row(client, engine, slot, BROKER)
    with db.get_sessionmaker()() as session:
        expected = matching._load_tx(session, uuid.UUID(expected_id))
        best = matching._best_for_expected(
            session, expected, ledger.trade_cash_lineage_set(session)
        )
        assert best is not None and str(best.candidate_id) == broker
        assert best.tier is core_matching.Tier.PROPOSED and not best.ambiguous
        p2p_claim = matching._claim(session, expected, matching._load_tx(session, uuid.UUID(p2p)))
        assert p2p_claim is not None and p2p_claim.tier is core_matching.Tier.PROPOSED
        assert p2p_claim.score < best.score - core_matching.AMBIGUITY_MARGIN


@pytest.mark.parametrize("first", ["p2p", "broker"])
def test_in_one_sync_the_better_row_is_proposed(
    seeded: None, client: TestClient, migrated_engine: Engine, first: str
) -> None:
    expected_id, slot = _schedule(client)
    rows = {"p2p": P2P, "broker": BROKER}
    ids = {
        name: _row(client, migrated_engine, slot, rows[name])
        for name in (first, *(n for n in rows if n != first))
    }
    _run(client)
    (live,) = _live(migrated_engine)
    assert (live["expected_id"], live["posted_id"], live["state"]) == (
        expected_id,
        ids["broker"],
        "proposed",
    )


def test_a_better_row_in_a_later_sync_replaces_the_proposal(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """The bug: the P2P row is proposed in the first sync; the better row that
    arrives in the second sync used to stay unmatched behind it."""
    expected_id, slot = _schedule(client)
    p2p = _row(client, migrated_engine, slot, P2P)
    assert _run(client)["proposed"] == 1
    (old,) = _live(migrated_engine)
    assert old["posted_id"] == p2p
    broker = _row(client, migrated_engine, slot, BROKER)
    _run(client)
    (live,) = _live(migrated_engine)
    assert (live["expected_id"], live["posted_id"], live["state"]) == (
        expected_id,
        broker,
        "proposed",
    )
    # The old proposal is withdrawn, not rejected by anyone: its card is
    # withdrawn, the P2P row is free, and no rejection memory names it.
    with migrated_engine.connect() as conn:
        state, decided_by = conn.execute(
            text("SELECT state, decided_by FROM matches WHERE id = :id"), {"id": old["id"]}
        ).one()
    assert (state, decided_by) == ("rejected", None)
    with db.get_sessionmaker()() as session:
        (audit,) = session.execute(
            select(AuditLog).where(
                AuditLog.action == "match.rescind", AuditLog.entity_id == uuid.UUID(old["id"])
            )
        ).scalars()
        assert audit.actor_token_id is None
        assert audit.before_after is not None
        assert audit.before_after["after"]["reason"] == "better_candidate"
    (card,) = _cards(client)
    assert card["draft"]["posted_id"] == broker
    (withdrawn,) = _cards(client, "withdrawn")
    assert withdrawn["draft"]["posted_id"] == p2p
    assert uuid.UUID(p2p) not in _rejection_memory(expected_id)
    unmatched = client.get("/matching/unmatched", params={"direction": "posted"}).json()
    assert p2p in {row["transaction_id"] for row in unmatched}


def test_the_issue_s_transfer_schedule(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """The issue's own shape: a transfer to a retirement account, to the broker."""
    resp = client.post(
        "/accounts", json={"name": "Retirement", "type": "savings", "path": "assets.retirement"}
    )
    assert resp.status_code == 201, resp.text
    expected_id, slot = _schedule(
        client,
        category=None,
        counterparty_account="assets.retirement",
        autopost_policy="wait_for_match",
    )
    _row(client, migrated_engine, slot, P2P)
    _run(client)
    broker = _row(client, migrated_engine, slot, BROKER)
    _run(client)
    (live,) = _live(migrated_engine)
    assert (live["expected_id"], live["posted_id"], live["state"]) == (
        expected_id,
        broker,
        "proposed",
    )


def test_a_lower_row_in_a_later_sync_replaces_nothing(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    expected_id, slot = _schedule(client)
    broker = _row(client, migrated_engine, slot, BROKER)
    _run(client)
    before = _snapshot(migrated_engine)
    _row(client, migrated_engine, slot, P2P)
    assert _run(client)["proposed"] == 0
    (live,) = _live(migrated_engine)
    assert (live["expected_id"], live["posted_id"]) == (expected_id, broker)
    assert _snapshot(migrated_engine) == before


def test_a_row_that_scores_the_same_replaces_nothing(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """The higher ID wins the tie-break, but the ambiguity keeps the first proposal."""
    _, slot = _schedule(client)
    first = _row(client, migrated_engine, slot, BROKER, transaction_id=uuid.UUID(int=1))
    assert _run(client)["proposed"] == 1

    _row(client, migrated_engine, slot, BROKER, transaction_id=uuid.UUID(int=2))
    assert _run(client)["proposed"] == 0
    (live,) = _live(migrated_engine)
    assert live["posted_id"] == first


def test_a_row_only_slightly_better_replaces_nothing(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """The same P2P amount, one day nearer the occurrence: better, but within
    the ambiguity margin of the proposal's row, so it replaces nothing."""
    _, slot = _schedule(client)
    first = _row(client, migrated_engine, slot, ("-104.00", -1, "ZELLE TO BROKER"))
    _run(client)
    _row(client, migrated_engine, slot, ("-104.00", 0, "ZELLE TO BROKER"))
    before = _snapshot(migrated_engine)
    assert _run(client)["proposed"] == 0
    (live,) = _live(migrated_engine)
    assert live["posted_id"] == first
    assert _snapshot(migrated_engine) == before


def test_two_bills_from_one_payee_keep_their_rows(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """Two fixed bills from one payee due the same day, 500.00 and 240.00.
    The 500.00 row (two days late) is proposed for the 500.00 bill; then a
    250.00 row on the day arrives. It scores a little higher for the 500.00
    bill than its own row, which meets every criterion and so comes first: the
    bill must not take the other (the 240.00 bill would then take the freed
    500.00 row and both would hold the wrong one), in either order."""
    bill_500, slot = _schedule(client, amount="-500.00")
    bill_240, _ = _schedule(client, amount="-240.00")
    row_500 = _row(client, migrated_engine, slot, ("-500.00", 2, "BROKER BUY"))
    with db.get_sessionmaker()() as session:
        claimed = ledger.trade_cash_lineage_set(session)
        for bill in (bill_500, bill_240):
            matching._match_expected(
                session, matching._load_tx(session, uuid.UUID(bill)), claimed=claimed
            )
        session.commit()
    assert [(m["expected_id"], m["posted_id"]) for m in _live(migrated_engine)] == [
        (bill_500, row_500)
    ]
    row_250 = _row(client, migrated_engine, slot, ("-250.00", 0, "BROKER BUY"))
    with db.get_sessionmaker()() as session:
        expected = matching._load_tx(session, uuid.UUID(bill_500))
        best = matching._best_for_expected(
            session,
            expected,
            ledger.trade_cash_lineage_set(session),
            proposed_row=matching._load_tx(session, uuid.UUID(row_500)),
        )
        assert best is not None and str(best.candidate_id) == row_500
    for order in ((bill_500, bill_240), (bill_240, bill_500)):
        with db.get_sessionmaker()() as session:
            claimed = ledger.trade_cash_lineage_set(session)
            for bill in order:
                matching._match_expected(
                    session, matching._load_tx(session, uuid.UUID(bill)), claimed=claimed
                )
            outcome = {(m["expected_id"], m["posted_id"]) for m in _live_in(session)}
            session.rollback()
        assert outcome == {(bill_500, row_500), (bill_240, row_250)}, order


def test_a_second_charge_from_the_payee_does_not_take_the_bill(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """A one-time bill of 120.00; the 118.40 autopay three days early is
    proposed. A 25.00 charge from the same payee on the bill's day scores a
    little higher, and ambiguous: the bill keeps the autopay. (A scheduled
    bill: a row no schedule made matches by exact amount, decision 222.)"""
    resp = client.post(
        "/schedules",
        json={
            "account": CHECKING,
            "category": CATEGORY,
            "once": True,
            "dtstart": today().isoformat(),
            "amount": "-120.00",
            "payee": "City Power",
        },
    )
    assert resp.status_code == 201, resp.text
    (instance,) = client.get(f"/schedules/{resp.json()['id']}").json()["instances"]
    bill_id = str(instance["transaction_id"])
    autopay = _row(client, migrated_engine, today(), ("-118.40", -3, "CITY POWER"))
    _run(client)
    assert [(m["expected_id"], m["posted_id"]) for m in _live(migrated_engine)] == [
        (bill_id, autopay)
    ]
    _row(client, migrated_engine, today(), ("-25.00", 0, "CITY POWER"))
    before = _snapshot(migrated_engine)
    _run(client)
    assert [(m["expected_id"], m["posted_id"]) for m in _live(migrated_engine)] == [
        (bill_id, autopay)
    ]
    assert _snapshot(migrated_engine) == before


def test_a_second_pass_after_the_replacement_changes_nothing(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    _, slot = _schedule(client)
    _row(client, migrated_engine, slot, P2P)
    _run(client)
    _row(client, migrated_engine, slot, BROKER)
    _run(client)
    before = _snapshot(migrated_engine)
    assert _run(client)["proposed"] == 0
    assert _snapshot(migrated_engine) == before


@pytest.mark.parametrize("recommend", [False, True])
def test_a_certain_better_row_settles_or_is_recommended(
    seeded: None, client: TestClient, migrated_engine: Engine, recommend: bool
) -> None:
    """The row at the exact amount is certain: on its own it settles the
    occurrence (replacing the proposal, as before); under Recommend it is
    proposed with reason ``recommend`` in the proposal's place."""
    if recommend:
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    expected_id, slot = _schedule(client)
    p2p = _row(client, migrated_engine, slot, P2P)
    _run(client)
    assert [m["posted_id"] for m in _live(migrated_engine)] == [p2p]
    broker = _row(client, migrated_engine, slot, ("-100.00", 0, "BROKER"))
    _run(client)
    (live,) = _live(migrated_engine)
    assert (live["expected_id"], live["posted_id"]) == (expected_id, broker)
    if recommend:
        assert (live["state"], live["review_reason"]) == ("proposed", "recommend")
    else:
        assert live["state"] == "confirmed"
    assert uuid.UUID(p2p) not in _rejection_memory(expected_id)


# --------------------------------------------------------------------------
# A proposal a person acted on stays
# --------------------------------------------------------------------------


def test_a_proposal_sent_back_to_review_is_never_replaced(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    _, slot = _schedule(client)
    p2p = _row(client, migrated_engine, slot, P2P)
    _run(client)
    (proposal,) = _live(migrated_engine)
    assert client.post(f"/matching/{proposal['id']}/confirm").status_code == 200
    resp = client.post(f"/matching/{proposal['id']}/review")
    assert resp.status_code == 200, resp.text
    _row(client, migrated_engine, slot, BROKER)
    _run(client)
    (live,) = _live(migrated_engine)
    assert (live["posted_id"], live["state"], live["review_reason"]) == (
        p2p,
        "proposed",
        "returned",
    )


def test_a_proposal_put_back_by_undoing_a_rejection_is_never_replaced(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """A person's (or an agent's) own proposal: undoing a rejection proposes
    the pair again on their authority (``propose_pair``, ``returned``)."""
    _, slot = _schedule(client)
    p2p = _row(client, migrated_engine, slot, P2P)
    _run(client)
    (card,) = _cards(client)
    resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "reject"})
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/suggestions/{card['id']}/undo")
    assert resp.status_code == 200, resp.text
    _row(client, migrated_engine, slot, BROKER)
    _run(client)
    (live,) = _live(migrated_engine)
    assert (live["posted_id"], live["state"], live["review_reason"]) == (
        p2p,
        "proposed",
        "returned",
    )


def test_a_confirmed_match_is_never_replaced(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    _, slot = _schedule(client)
    p2p = _row(client, migrated_engine, slot, P2P)
    _run(client)
    (proposal,) = _live(migrated_engine)
    assert client.post(f"/matching/{proposal['id']}/confirm").status_code == 200
    _row(client, migrated_engine, slot, BROKER)
    _run(client)
    (live,) = _live(migrated_engine)
    assert (live["posted_id"], live["state"]) == (p2p, "confirmed")


def test_the_withdrawn_row_is_proposed_again_when_it_is_the_best_again(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """The withdrawal is no rejection (decision 86 is untouched): once a
    person rejects the better row, the P2P row is the slot's best again and is
    proposed again, its card re-opened."""
    expected_id, slot = _schedule(client)
    p2p = _row(client, migrated_engine, slot, P2P)
    _run(client)
    broker = _row(client, migrated_engine, slot, BROKER)
    _run(client)
    (card,) = _cards(client)
    assert card["draft"]["posted_id"] == broker
    resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "reject"})
    assert resp.status_code == 200, resp.text
    _run(client)
    (live,) = _live(migrated_engine)
    assert (live["posted_id"], live["state"]) == (p2p, "proposed")
    (reopened,) = _cards(client)
    assert reopened["draft"]["posted_id"] == p2p
    assert _rejection_memory(expected_id) == {uuid.UUID(broker)}


# --------------------------------------------------------------------------
# Property: any arrival order ends with the slot's best row, and stays there
# --------------------------------------------------------------------------

ROW_VARIANTS = st.tuples(
    st.sampled_from(["-100.00", "-104.00", "-115.00", "-130.00", "-90.00"]),
    st.integers(-2, 2),
    st.sampled_from(["BROKER BUY", "ZELLE TO BROKER", "BROKER", "P2P PAYMENT"]),
)


def _claims(expected_id: str, row_ids: list[str]) -> dict[str, core_matching.Scored]:
    """What the occurrence makes of each row, computed without the pass: the
    matching and suggested ones only."""
    out: dict[str, core_matching.Scored] = {}
    with db.get_sessionmaker()() as session:
        expected = matching._load_tx(session, uuid.UUID(expected_id))
        for row_id in row_ids:
            scored = matching._claim(
                session, expected, matching._load_tx(session, uuid.UUID(row_id))
            )
            if scored is not None:
                out[row_id] = scored
    return out


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(rows=st.lists(ROW_VARIANTS, min_size=1, max_size=4), passes_between=st.booleans())
def test_any_arrival_order_ends_with_a_settled_choice(
    migrated_engine: Engine,
    client: TestClient,
    rows: list[tuple[str, int, str]],
    passes_between: bool,
) -> None:
    """Under Recommend (nothing settles, so every arrival can still move the
    slot): rows arrive one at a time, each followed by a pass (or all
    together). At the end exactly one live match holds the slot, no row is
    clearly better than its row (or another row contests the best), and
    further passes change nothing."""
    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code in (200, 201)
    _setup(client)
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    expected_id, slot = _schedule(client)
    ids = []
    for row in rows:
        ids.append(_row(client, migrated_engine, slot, row))
        if passes_between:
            _run(client)
    _run(client)
    claims = _claims(expected_id, ids)
    live = _live(migrated_engine)
    if not claims:
        assert live == []
        return
    (holder,) = live
    assert holder["expected_id"] == expected_id and holder["state"] == "proposed"
    best = max(claims, key=lambda row_id: (claims[row_id].rank, row_id))
    certain = claims[best].tier is core_matching.Tier.AUTO
    contested = any(
        row_id != best
        and (
            claim.tier is core_matching.Tier.AUTO
            if certain
            else claim.score >= claims[best].score - core_matching.AMBIGUITY_MARGIN
        )
        for row_id, claim in claims.items()
    )
    assert holder["posted_id"] == best or contested, (claims, holder)
    before = _snapshot(migrated_engine)
    _run(client)
    _run(client)
    assert _snapshot(migrated_engine) == before


# --------------------------------------------------------------------------
# A person deciding the old proposal while the pass replaces it
# --------------------------------------------------------------------------


def _scheduled_bill() -> uuid.UUID:
    """A one-time schedule's occurrence today, of the amount and payee
    ``Bills.bill`` uses: the scored path's bill (a row no schedule made
    matches by exact amount and is never scored, decision 222)."""
    from purser import schedules
    from tests.test_matching_concurrency import AMOUNT, BILLS

    with _session() as session:
        schedule = schedules.create_schedule(
            session,
            account_ref=CHECKING,
            rrule=None,
            once=True,
            dtstart=today(),
            amount_type="fixed",
            amount=AMOUNT,
            payee_name="City Power",
            category_path=BILLS,
            token=None,
        )
        assert isinstance(schedule, schedules.Schedule)
        session.commit()
        bill: uuid.UUID = session.execute(
            select(Transaction.id).where(
                Transaction.schedule_id == schedule.id, Transaction.status == "pending"
            )
        ).scalar_one()
        return bill


def _replaceable(bills: Bills) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """A one-time scheduled bill with the matcher's proposal on a row two
    days off, then a better row on the bill's day; both in the review tier
    (the payee does not agree). Returns (bill, old row, proposal, new row)."""
    bill = _scheduled_bill()
    old = bills.bank(payee="Power Utility", days=2)
    with _session() as session:
        assert matching.run_matching(session)["proposed"] == 1
        session.commit()
        proposal = session.execute(text("SELECT id FROM matches")).scalar_one()
    new = bills.bank(payee="Power Utility")
    return bill, old, proposal, new


def _state(match_id: uuid.UUID) -> str:
    with _session() as session:
        match = session.get(Match, match_id)
        assert match is not None
        return match.state


def _live_on(bill: uuid.UUID) -> list[tuple[uuid.UUID, str]]:
    with _session() as session:
        return [
            (m.posted_id, m.state)
            for m in session.execute(
                Match.__table__.select().where(
                    Match.expected_id == bill, Match.state.in_(matching.LIVE_MATCH_STATES)
                )
            ).all()
        ]


def _pass(stats: list[dict[str, int]]) -> Any:
    def run(session: Session) -> None:
        stats.append(matching.run_matching(session))

    return run


def test_an_accept_during_the_replacement_is_refused_not_the_pass(
    clean_db: None, migrated_engine: Engine
) -> None:
    """The pass holds the bill and has withdrawn the old proposal; a person's
    Accept on it waits for the bill and is then refused as decided since."""
    bills = Bills()
    bill, _, proposal, new = _replaceable(bills)
    stats: list[dict[str, int]] = []

    def accept(session: Session) -> None:
        matching.confirm_match(session, match_id=proposal, token=_token(session, bills.token_id))

    blocked, errors = _race(migrated_engine, _pass(stats), accept)
    assert blocked
    assert len(errors) == 1 and isinstance(errors[0], LedgerError), errors
    assert "decided since" in str(errors[0])
    assert stats and stats[0]["proposed"] == 1
    assert _state(proposal) == "rejected"
    assert _live_on(bill) == [(new, "proposed")]


def test_a_pass_during_an_accept_skips_the_bill(clean_db: None, migrated_engine: Engine) -> None:
    """A person's Accept holds the bill: the pass skips it without waiting,
    and the person's confirmation stands."""
    bills = Bills()
    bill, old, proposal, _ = _replaceable(bills)
    stats: list[dict[str, int]] = []

    def accept(session: Session) -> None:
        matching.confirm_match(session, match_id=proposal, token=_token(session, bills.token_id))

    blocked, errors = _race(migrated_engine, accept, _pass(stats))
    assert not blocked, "the pass waited on the person's Accept"
    assert not errors, errors
    assert stats and stats[0]["proposed"] == 0
    assert _live_on(bill) == [(old, "confirmed")]


def test_a_pass_during_a_reject_skips_the_bill(clean_db: None, migrated_engine: Engine) -> None:
    """A person's reject holds the old proposal's row: the pass leaves the
    bill without waiting; the rejection stands (remembered) and the next pass
    proposes the better row."""
    bills = Bills()
    bill, old, proposal, new = _replaceable(bills)
    stats: list[dict[str, int]] = []

    def reject(session: Session) -> None:
        matching.reject_match(session, match_id=proposal, token=_token(session, bills.token_id))

    blocked, errors = _race(migrated_engine, reject, _pass(stats))
    assert not blocked, "the pass waited on the person's reject"
    assert not errors, errors
    assert _state(proposal) == "rejected"
    with _session() as session:
        assert matching.run_matching(session)["proposed"] == 1
        session.commit()
    assert _live_on(bill) == [(new, "proposed")]
    assert old != new


def test_a_reject_during_the_replacement_is_refused(
    clean_db: None, migrated_engine: Engine
) -> None:
    bills = Bills()
    bill, _, proposal, new = _replaceable(bills)
    stats: list[dict[str, int]] = []

    def reject(session: Session) -> None:
        matching.reject_match(session, match_id=proposal, token=_token(session, bills.token_id))

    blocked, errors = _race(migrated_engine, _pass(stats), reject)
    assert blocked
    assert len(errors) == 1 and isinstance(errors[0], matching.MatchDecided), errors
    assert _live_on(bill) == [(new, "proposed")]
