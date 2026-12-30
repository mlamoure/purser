"""The ledger-wide transfer reads stay cheap on a big history without
changing what they answer: ``_open_transfer_legs`` loads only the rows the
plain transfer shape can fit, and the inbox sync reads the pairs of the
amounts its cards can have, not every pair of the history.

Synthetic data only."""

import uuid
from datetime import timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

import purser.db
from purser import clock, matching, transfers
from purser.models import Suggestion, Transaction
from tests.conftest import PinnedClock
from tests.test_matching import _imported
from tests.test_transfer_pair_suggestions import (
    CARD,
    CHECKING,
    SAVINGS,
    _ago,
    _cards,
    _pair,
    _pass,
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
