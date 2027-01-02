"""The ledger-wide transfer reads stay cheap on a big history without
changing what they answer: ``_open_transfer_legs`` loads only the rows the
plain transfer shape can fit, and the inbox sync reads the pairs of the
amounts its cards can have, not every pair of the history.

Synthetic data only."""

import uuid
from collections import Counter
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select, true
from sqlalchemy.orm import Session

import purser.db
from purser import clock, matching, transfers
from purser.models import Account, Event, Suggestion, Transaction
from tests.conftest import ADMIN_SETUP, PinnedClock, reset_db
from tests.test_entry_counts_until_cleared import _transfer_receipt
from tests.test_hand_entry_settlement import _connect
from tests.test_matching import _imported
from tests.test_pending_transfer_match import _occurrence
from tests.test_transfer_pair_suggestions import (
    CARD,
    CHECKING,
    SAVINGS,
    _ago,
    _cards,
    _decide,
    _pair,
    _pass,
    _post,
    seeded,  # noqa: F401
)

DINING = "expenses.dining"


def _ok(resp: object) -> dict:  # type: ignore[type-arg]
    assert resp.status_code in (200, 201), resp.text  # type: ignore[attr-defined]
    return resp.json()  # type: ignore[attr-defined,no-any-return]


def test_the_prefilter_loads_the_legs_the_exact_check_would(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """A plain transfer, a split, a categorized row (a virtual posting), a
    multi-posting row and one-sided bank rows: the legs are those of every
    live row ``is_transfer_shaped`` accepts, no fewer."""
    _ok(
        client.post(
            "/categories", json={"name": "Dining", "type": "category_expense", "path": DINING}
        )
    )
    plain = _ok(
        client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": "40.00",
                "date": _ago(3).isoformat(),
                "status": "pending",
            },
        )
    )["id"]
    categorized = _ok(
        client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": DINING,
                "amount": "-40.00",
                "date": _ago(3).isoformat(),
            },
        )
    )["id"]
    split = _ok(
        client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": DINING,
                "amount": "-90.00",
                "date": _ago(3).isoformat(),
            },
        )
    )["id"]
    _ok(
        client.put(
            f"/transactions/{split}/split",
            json={
                "lines": [
                    {"category": f"[{SAVINGS}]", "amount": "-60.00"},
                    {"category": DINING, "amount": "-30.00"},
                ]
            },
        )
    )
    _pair(client, migrated_engine, "75.00", 5, 4)
    _imported(client, migrated_engine, CARD, "-12.00", _ago(2))

    with purser.db.get_sessionmaker()() as session:
        live = session.scalars(
            select(Transaction).where(
                Transaction.status.in_(matching.MATCHABLE_STATUSES),
                Transaction.superseded_by.is_(None),
            )
        ).all()
        exact = {t.id for t in live if transfers.is_transfer_shaped(t)}
        legs = transfers._open_transfer_legs(session)
        assert {leg.transfer.id for leg in legs} == exact
        assert str(plain) in {str(i) for i in exact}
        assert str(categorized) not in {str(leg.transfer.id) for leg in legs}
        assert str(split) not in {str(leg.transfer.id) for leg in legs}
        assert transfers._open_transfer_legs(session, entered_only=True) == []


def test_a_card_that_aged_past_the_window_is_kept(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    """The sync reads only the amounts of recent rows, yet an open card whose
    pair is now older than the lookback stays open, its pair still a
    candidate (the whole-history read keeps it)."""
    out_id, in_id = _pair(client, migrated_engine, "310.00", 59, 58)
    assert _pass()["transfer_pair_cards_created"] == 1
    (card,) = _cards(client)

    pinned_clock.advance(timedelta(days=10))  # the pair's newer leg is now 68 days old
    # A busier recent ledger: other amounts only, so nothing recent carries 310.00.
    _pair(client, migrated_engine, "17.00", 3, 2)
    stats = _pass()

    assert stats["transfer_pair_cards_withdrawn"] == 0
    assert {c["id"]: c["status"] for c in _cards(client)}[card["id"]] == "open"
    with purser.db.get_sessionmaker()() as session:
        cutoff = clock.ledger_today() - timedelta(days=60)
        assert (
            max(
                tx.date
                for tx in session.scalars(
                    select(Transaction).where(Transaction.id.in_([out_id, in_id]))
                )
            )
            < cutoff
        )
        assert Decimal("310.00") not in transfers.candidate_amounts(session, since=cutoff)
        assert Decimal("310.00") in transfers._sync_amounts(session, cutoff)
        full = {(p.outgoing_id, p.incoming_id) for p, _, _ in transfers.candidate_pairs(session)}
        narrowed = {
            (p.outgoing_id, p.incoming_id)
            for p, _, _ in transfers.candidate_pairs(
                session, amounts=transfers._sync_amounts(session, cutoff)
            )
        }
        assert narrowed <= full
        assert (uuid.UUID(out_id), uuid.UUID(in_id)) in narrowed
        assert session.scalars(select(Suggestion.status)).all() == ["open"] * 2


# ---------------------------------------------------------------------------
# The narrowed sync against the whole-history one, on the same ledger
# ---------------------------------------------------------------------------


def _filed_state(session: Session) -> tuple[dict[str, Any], list[str]]:
    """What a sync leaves behind: every card by its fingerprint, and the
    pairs a ``transfer.candidate`` event was ever emitted for."""
    session.flush()
    cards = {
        card.fingerprint: (
            card.status,
            card.draft,
            card.evidence,
            card.snooze_until,
            card.seen_count,
        )
        for card in session.scalars(
            select(Suggestion).where(Suggestion.kind == "transfer_pair")
        ).all()
    }
    events = session.scalars(select(Event.dedup_key).where(Event.type == "transfer.candidate"))
    return cards, sorted(str(key) for key in events)


def _legs(session: Session, **narrowed: Any) -> Counter[tuple[object, ...]]:
    return Counter(
        (
            leg.transfer.id,
            leg.account_id,
            leg.amount,
            leg.counterparty_account_id,
            leg.entry_window,
            leg.has_original,
            leg.first_entry_receipt,
        )
        for leg in transfers._open_transfer_legs(session, **narrowed)
    )


def _sync_reads_the_whole_history() -> dict[str, int]:
    """One day's pass, its sync run twice on the same ledger: reading every
    pair and every leg of the history (rolled back), then as it is narrowed
    (committed). Both must leave the same cards and events, and every form
    ``_open_transfer_legs`` is asked in must answer the same legs."""
    with purser.db.get_sessionmaker()() as session:
        transfers.auto_link_pass(session)
        session.commit()
    with purser.db.get_sessionmaker()() as session, pytest.MonkeyPatch.context() as patch:
        patch.setattr(transfers, "_sync_amounts", lambda session, since: None)
        patch.setattr(transfers, "_plain_shape_clause", true)
        whole = transfers.sync_candidate_suggestions(session), _filed_state(session)
        session.rollback()
        accounts = session.scalars(select(Account.id).where(Account.is_virtual.is_(False))).all()
        every = _legs(session)
        transfer_ids = {row[0] for row in every}
        by_account = {account: _legs(session, account_id=account) for account in accounts}
    with purser.db.get_sessionmaker()() as session:
        assert _legs(session) == every
        assert {a: _legs(session, account_id=a) for a in accounts} == by_account
        for transfer_id in transfer_ids:
            want = Counter({row: n for row, n in every.items() if row[0] == transfer_id})
            assert _legs(session, among=[transfer_id]) == want
        entered = {
            leg.transfer.id
            for leg in transfers._open_transfer_legs(session)
            if leg.transfer.entry_terms is not None
        }
        want = Counter({row: n for row, n in every.items() if row[0] in entered})
        assert _legs(session, entered_only=True) == want
        narrowed = transfers.sync_candidate_suggestions(session), _filed_state(session)
        session.commit()
    assert narrowed == whole
    return narrowed[0]


def _card_statuses(client: TestClient) -> dict[str, list[str]]:
    """The cards' statuses by the amount their draft names."""
    found: dict[str, list[str]] = {}
    for card in _cards(client):
        found.setdefault(f"{Decimal(card['draft']['amount']):.2f}", []).append(card["status"])
    return {amount: sorted(statuses) for amount, statuses in found.items()}


def _amount(client: TestClient, tx_id: str, amount: str) -> None:
    _ok(client.patch(f"/transactions/{tx_id}", json={"amount": amount}))


def test_each_way_a_card_ages_ends_as_the_whole_history_ends_it(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    """Cards filed inside the window, then changed after it closed on them,
    when no recent row carries their amounts any more."""
    engine = migrated_engine
    _connect(CHECKING, SAVINGS)
    # Every pair waits for the person: nothing links on its own.
    _ok(client.put("/config", json={"auto_match": "recommend"}))
    _pair(client, engine, "310.00", 50, 49)
    one_out, _ = _pair(client, engine, "320.00", 50, 49)
    both_out, both_in = _pair(client, engine, "330.00", 50, 49)
    voided_out, _ = _pair(client, engine, "340.00", 50, 49)
    linked_out, _ = _pair(client, engine, "350.00", 50, 49)
    _pair(client, engine, "360.00", 50, 49)  # snoozed below
    _pair(client, engine, "370.00", 50, 49)  # a second exact candidate follows
    _imported(client, engine, SAVINGS, "370.00", _ago(48), content_hash="second-candidate")
    # Only the recommendation band reaches it, until a closer row turns up.
    _pair(client, engine, "380.00", 50, 43)
    # The pair's newer row alone is inside the window.
    _pair(client, engine, "390.00", 63, 59)
    pending_out, _ = _pair(client, engine, "400.00", 50, 49, out_status="pending")
    early_out, _ = _pair(client, engine, "410.00", 30, 29, out_status="pending")
    _pair(client, engine, "420.00", 90, 89)  # never recent enough for a card
    assert _sync_reads_the_whole_history()["transfer_pair_cards_created"] == 10
    (snoozed,) = [c for c in _cards(client) if Decimal(c["draft"]["amount"]) == 360]
    assert _decide(client, snoozed["id"], decision="snooze").status_code == 200

    pinned_clock.advance(timedelta(days=5))
    _post(client, engine, early_out)  # the bank posts it: now a card
    _occurrence(client, enter=True)
    _transfer_receipt(CHECKING, "-117.35", description="Transfer to Reserve")
    assert _sync_reads_the_whole_history()["transfer_pair_cards_created"] == 2
    assert {"410.00", "117.35"} <= _card_statuses(client).keys()

    pinned_clock.advance(timedelta(days=25))  # every first card is past the window
    assert _sync_reads_the_whole_history()["transfer_pair_cards_withdrawn"] == 0
    _amount(client, one_out, "-321.00")
    _amount(client, both_out, "-333.00")
    _amount(client, both_in, "333.00")
    _ok(client.post(f"/transactions/{voided_out}/void"))
    _ok(client.patch(f"/transactions/{linked_out}", json={"category": f"[{CARD}]"}))
    _imported(client, engine, SAVINGS, "380.00", _ago(79), content_hash="closer-row")
    _post(client, engine, pending_out)  # too old for a card by now
    # An aged card's amount, recent again on one side only.
    _imported(client, engine, CHECKING, "-310.00", _ago(1), content_hash="one-side")
    _sync_reads_the_whole_history()

    assert _card_statuses(client) == {
        "117.35": ["open"],
        "310.00": ["open"],
        "320.00": ["withdrawn"],  # the sides no longer cancel
        "330.00": ["open"],  # both corrected to 333.00: still a pair, its draft as filed
        "340.00": ["withdrawn"],
        "350.00": ["withdrawn"],  # the edit linked it, not the card
        "360.00": ["open"],
        "370.00": ["open", "open"],
        "380.00": ["withdrawn"],  # the closer row takes its side
        "390.00": ["open"],
        "410.00": ["open"],
    }

    pinned_clock.advance(timedelta(days=70))  # the first receipt's card ages too
    _sync_reads_the_whole_history()
    assert _card_statuses(client)["117.35"] == ["open"]


AMOUNTS = ("20.00", "35.00", "50.00")
PATHS = (CHECKING, SAVINGS, CARD)
_ROW = st.integers(0, 11)
_PAIR = st.tuples(
    st.just("pair"),
    st.integers(0, 2),  # from
    st.integers(1, 2),  # to = from + step
    st.sampled_from(AMOUNTS),
    st.sampled_from([0, 2, 30, 52, 58, 59, 60, 61]),  # the newer side's age
    st.integers(0, 8),  # days apart
    st.sampled_from(["posted", "posted", "posted", "pending"]),
)
_CHANGE = st.one_of(
    st.tuples(st.just("transfer"), st.integers(0, 2), st.integers(1, 2), st.sampled_from(AMOUNTS)),
    st.tuples(st.just("correct"), _ROW, st.sampled_from(AMOUNTS)),
    st.tuples(st.just("correct_card"), _ROW, st.sampled_from((*AMOUNTS, "65.00"))),
    st.tuples(st.just("void"), _ROW),
    st.tuples(st.just("convert"), _ROW, st.integers(0, 2)),
    st.tuples(st.just("bank_posts"), _ROW),
    st.tuples(st.just("decide"), _ROW, st.sampled_from(["snooze", "reject"])),
)
DAYS = st.lists(
    st.tuples(st.sampled_from([1, 4, 30, 61]), st.lists(_CHANGE | _PAIR, min_size=1, max_size=4)),
    min_size=2,
    max_size=4,
)


# Its own time limit (#1444), as the candidate list's own property has.
@pytest.mark.timeout(600)
@settings(
    max_examples=20,
    deadline=None,
    print_blob=True,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(first=st.lists(_PAIR, min_size=3, max_size=5), days=DAYS)
def test_the_narrowed_sync_files_what_the_whole_history_files(
    migrated_engine: Engine,
    client: TestClient,
    pinned_clock: PinnedClock,
    first: list[tuple[Any, ...]],
    days: list[tuple[int, list[tuple[Any, ...]]]],
) -> None:
    """Days of bank rows, manual transfers, corrections, voids, conversions,
    pendings that post and decided cards, a few amounts on three accounts so
    that rows compete. A step the ledger refuses changes nothing."""
    start = pinned_clock.instant
    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
    for name, type_, path in (
        ("Everyday", "checking", CHECKING),
        ("Reserve", "savings", SAVINGS),
        ("Rewards", "credit_card", CARD),
    ):
        _ok(client.post("/accounts", json={"name": name, "type": type_, "path": path}))
    _connect(CHECKING, SAVINGS)
    rows: list[str] = []
    pendings: list[str] = []

    def take(step: tuple[Any, ...]) -> None:
        kind, *args = step
        if kind == "pair":
            source, hop, amount, age, apart, status = args
            for path, signed, ago, state in (
                (PATHS[source], f"-{amount}", age + apart, status),
                (PATHS[(source + hop) % 3], amount, age, "posted"),
            ):
                row = _imported(
                    client,
                    migrated_engine,
                    path,
                    signed,
                    _ago(ago),
                    payee="EXAMPLE BANK ROW",
                    status=state,
                    content_hash=f"hash-{uuid.uuid4()}",
                )
                (pendings if state == "pending" else rows).append(row)
        elif kind == "transfer":
            source, hop, amount = args
            client.post(
                "/transactions/transfer",
                json={
                    "from_account": PATHS[source],
                    "to_account": PATHS[(source + hop) % 3],
                    "amount": amount,
                    "date": _ago(1).isoformat(),
                    "status": "pending",
                },
            )
        elif kind in ("correct_card", "decide"):
            cards = [c for c in _cards(client) if c["status"] == "open"]
            if not cards:
                return
            card = cards[args[0] % len(cards)]
            if kind == "decide":
                _decide(client, card["id"], decision=args[1])
                return
            for side, sign in (("outgoing_id", "-"), ("incoming_id", "")):
                done = client.patch(
                    f"/transactions/{card['draft'][side]}", json={"amount": f"{sign}{args[1]}"}
                )
                event(f"correct_card: {done.status_code}")
        elif kind == "bank_posts":
            if pendings:
                rows.append(_post(client, migrated_engine, pendings.pop(args[0] % len(pendings))))
        elif rows:
            row = rows[args[0] % len(rows)]
            if kind == "void":
                done = client.post(f"/transactions/{row}/void")
            elif kind == "convert":
                done = client.patch(
                    f"/transactions/{row}", json={"category": f"[{PATHS[args[1]]}]"}
                )
            else:
                current = client.get(f"/transactions/{row}").json().get("amount") or "0"
                sign = "-" if Decimal(current) < 0 else ""
                done = client.patch(f"/transactions/{row}", json={"amount": f"{sign}{args[1]}"})
            event(f"{kind}: {done.status_code}")

    try:
        for later, steps in [(0, first), *days]:
            pinned_clock.advance(timedelta(days=later))
            for step in steps:
                take(step)
            stats = _sync_reads_the_whole_history()
            if stats["transfer_pair_cards_created"]:
                event("a day filed a card")
            if stats["transfer_pair_cards_withdrawn"]:
                event("a day withdrew a card")
            cutoff = clock.ledger_today() - timedelta(days=60)
            if any(
                c["status"] == "open" and c["draft"]["incoming_date"] < cutoff.isoformat()
                for c in _cards(client)
            ):
                event("an open card past the window")
    finally:
        pinned_clock.set(start)
