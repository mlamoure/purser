"""A match sent back to review stays the person's when its bank row is
replaced (#1137, decision 220).

"Send to review" turns a match into an open card with ``review_reason =
returned``, which only a person settles (decision 142). When the bank row of
that card is replaced, by the posted row of a pending charge or by the
transfer it merges into, the pair is proposed again on the replacement with
``returned``, as rejection memory follows a row to its successor (decision
86): the matcher does not decide that bill afresh.

The example: a bill of 80.00 to Example Store is matched on its own to a
pending card charge of 80.00; the person sends it back to review; the next
day the charge posts.

Synthetic data only; dates from the pinned clock (#533); money is Decimal
strings (guardrail 1).
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser import db
from purser.models import Transaction
from tests.conftest import today
from tests.test_matching import _imported

CHECKING = "assets.checking"
SAVINGS = "assets.savings"
BILL_PAYEE = "Example Store"
BANK_PAYEE = "EXAMPLE STORE"


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    for name, type_, path in (
        ("Checking", "checking", CHECKING),
        ("Savings", "savings", SAVINGS),
    ):
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    resp = admin_client.post(
        "/categories",
        json={"name": "Shopping", "type": "category_expense", "path": "expenses.shopping"},
    )
    assert resp.status_code == 201, resp.text


def _bill(client: TestClient, amount: str = "-80.00", days: int = 0) -> str:
    resp = client.post(
        "/transactions",
        json={
            "account": CHECKING,
            "category": "expenses.shopping",
            "amount": amount,
            "date": (today() + timedelta(days=days)).isoformat(),
            "payee": BILL_PAYEE,
            "status": "expected",
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _bank(
    client: TestClient,
    engine: Engine,
    amount: str = "-80.00",
    days: int = 0,
    *,
    status: str = "posted",
    account: str = CHECKING,
    payee: str = BANK_PAYEE,
) -> str:
    return _imported(
        client, engine, account, amount, today() + timedelta(days=days), payee, status=status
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


def _send_to_review(client: TestClient, engine: Engine, bank_id: str) -> str:
    """Send the confirmed match on ``bank_id`` back to review; returns the
    expected row the returned proposal holds (the unmatch clone)."""
    (confirmed,) = [m for m in _live(engine) if m["posted_id"] == bank_id]
    assert confirmed["state"] == "confirmed"
    resp = client.post(f"/matching/{confirmed['id']}/review")
    assert resp.status_code == 200, resp.text
    (returned,) = [m for m in _live(engine) if m["posted_id"] == bank_id]
    assert (returned["state"], returned["review_reason"]) == ("proposed", "returned")
    return str(returned["expected_id"])


def _returned_on_pending(client: TestClient, engine: Engine) -> tuple[str, str]:
    """The issue's example up to the posting: a bill matched on its own to a
    pending charge, sent back to review. Returns (bill, pending)."""
    _bill(client)
    pending = _bank(client, engine, status="pending")
    assert _run(client)["auto_matched"] == 1
    return _send_to_review(client, engine, pending), pending


def _void(pending_id: str, successor_id: str | None) -> None:
    """The feed voids the pending row (the reconciler's step, #273)."""
    from purser.feed import reconcile

    with db.get_sessionmaker()() as session:
        pending = session.get(Transaction, uuid.UUID(pending_id))
        assert pending is not None
        successor = session.get(Transaction, uuid.UUID(successor_id)) if successor_id else None
        reconcile.void_pending(session, pending, successor=successor)
        session.commit()


def _open_cards(client: TestClient) -> list[dict[str, Any]]:
    resp = client.get("/suggestions", params={"kind": "match", "status": "open"})
    assert resp.status_code == 200, resp.text
    return list(resp.json())


def _audit(client: TestClient, action: str) -> list[dict[str, Any]]:
    resp = client.get("/audit", params={"action": action})
    assert resp.status_code == 200, resp.text
    return list(resp.json()["items"])


def _assert_returned_card(
    client: TestClient, engine: Engine, bill: str, bank_id: str, via: str
) -> None:
    """``bill`` holds an open ``returned`` card on ``bank_id``, made by the
    system's carry, and nothing is settled."""
    (live,) = _live(engine)
    assert (live["expected_id"], live["posted_id"], live["state"], live["review_reason"]) == (
        bill,
        bank_id,
        "proposed",
        "returned",
    )
    (card,) = _open_cards(client)
    assert card["draft"]["posted_id"] == bank_id
    assert card["snooze_until"] is None
    assert client.get(f"/transactions/{bill}").json()["status"] == "expected"
    proposed = [
        a
        for a in _audit(client, "match.propose")
        if a["before_after"]["after"]["posted_id"] == bank_id
    ]
    (carry,) = proposed
    assert carry["actor_token_id"] is None  # no person acted
    assert carry["before_after"]["after"]["review_reason"] == "returned"
    assert carry["before_after"]["after"]["via"] == via
    # Decision 142: no pass settles it, under "match on its own".
    stats = _run(client)
    assert (stats["auto_matched"], stats["rule_confirmed"], stats["proposed"]) == (0, 0, 0)
    assert [m["state"] for m in _live(engine)] == ["proposed"]


# --------------------------------------------------------------------------
# The pending row posts
# --------------------------------------------------------------------------


def test_the_posted_row_holds_the_returned_card(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    bill, pending = _returned_on_pending(client, migrated_engine)
    # Snoozed for later: the card on the posted row is open all the same.
    (card,) = _open_cards(client)
    resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "snooze"})
    assert resp.status_code == 200, resp.text
    assert _open_cards(client) == []
    posted = _bank(client, migrated_engine, days=1)

    _void(pending, posted)

    _assert_returned_card(client, migrated_engine, bill, posted, via="pending_posted")
    # The old proposal's withdrawal keeps its own audit row.
    (rescinded,) = [
        a
        for a in _audit(client, "match.rescind")
        if a["before_after"]["after"]["posted_id"] == pending
    ]
    assert rescinded["before_after"]["after"]["reason"] == "pending_posted"


def test_a_posted_amount_that_differs_still_holds_the_returned_card(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """A tip added when the charge posts: the bank line is the same, and the
    pair is still the person's question, at the posted amount."""
    bill, pending = _returned_on_pending(client, migrated_engine)
    posted = _bank(client, migrated_engine, "-96.00", days=1)

    _void(pending, posted)

    _assert_returned_card(client, migrated_engine, bill, posted, via="pending_posted")
    with migrated_engine.connect() as conn:
        variance = conn.execute(
            text("SELECT variance FROM matches WHERE posted_id = :p"), {"p": posted}
        ).scalar_one()
    assert Decimal(variance) == Decimal("-16.00")


def test_a_posted_row_another_match_holds_takes_no_proposal(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """The replacement cannot hold the card: nothing is proposed, nothing
    fails, and the next pass decides the bill as any bill."""
    bill, pending = _returned_on_pending(client, migrated_engine)
    other = _bill(client, days=1)
    posted = _bank(client, migrated_engine, days=1)
    resp = client.post("/matching/match", json={"expected_id": other, "posted_id": posted})
    assert resp.status_code == 200, resp.text

    _void(pending, posted)

    assert [(m["expected_id"], m["state"]) for m in _live(migrated_engine)] == [
        (other, "confirmed")
    ]
    assert client.get(f"/transactions/{bill}").json()["status"] == "expected"
    assert _run(client)["unmatched"] == 1


def test_a_matcher_proposal_on_a_pending_row_is_decided_as_today(
    seeded: None, admin_client: TestClient, migrated_engine: Engine
) -> None:
    """A proposal no person returned is the matcher's: when its pending row
    posts, the bill is decided afresh and a certain pair settles on its own."""
    client = admin_client
    bill = _bill(client)
    pending = _bank(client, migrated_engine, status="pending")
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    assert _run(client)["proposed"] == 1
    assert client.delete("/config/auto_match").status_code == 200
    posted = _bank(client, migrated_engine, days=1)

    _void(pending, posted)

    (live,) = _live(migrated_engine)
    assert (live["posted_id"], live["state"]) == (posted, "confirmed")
    assert client.get(f"/transactions/{bill}").json()["status"] == "void"
    assert _audit(client, "match.propose")[0]["before_after"]["after"].get("via") is None


@pytest.mark.parametrize("decision", ["accept", "reject"])
def test_the_carried_card_is_decided_like_any_returned_card(
    seeded: None, client: TestClient, migrated_engine: Engine, decision: str
) -> None:
    from purser import suggestions

    bill, pending = _returned_on_pending(client, migrated_engine)
    posted = _bank(client, migrated_engine, days=1)
    _void(pending, posted)
    (card,) = _open_cards(client)

    resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": decision})
    assert resp.status_code == 200, resp.text

    if decision == "accept":
        (live,) = _live(migrated_engine)
        assert (live["expected_id"], live["posted_id"], live["state"]) == (
            bill,
            posted,
            "confirmed",
        )
        assert client.get(f"/transactions/{bill}").json()["status"] == "void"
        return
    assert _live(migrated_engine) == []
    with db.get_sessionmaker()() as session:
        expected = session.get(Transaction, uuid.UUID(bill))
        assert expected is not None
        assert uuid.UUID(posted) in suggestions.rejected_bank_rows(session, expected)
    # The rejection memory holds: the posted row is never proposed again.
    stats = _run(client)
    assert (stats["auto_matched"], stats["proposed"]) == (0, 0)
    assert _live(migrated_engine) == []


def test_a_busy_bill_is_skipped_without_waiting(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """The feed may hold the balance watermark when it voids the pending, so
    the carried proposal takes the bill's row (level 1 of the lock order)
    and the posted row's bank line only without waiting: a bill another
    writer holds gets no proposal now and is left for the next pass."""
    bill, pending = _returned_on_pending(client, migrated_engine)
    posted = _bank(client, migrated_engine, days=1)

    with migrated_engine.connect() as holder:
        holder.begin()
        holder.execute(
            text("SELECT id FROM transactions WHERE id = :id FOR NO KEY UPDATE"), {"id": bill}
        )
        from purser.feed import reconcile

        with db.get_sessionmaker()() as session:
            # A wait would fail here rather than hang the test.
            session.execute(text("SET LOCAL lock_timeout = '5s'"))
            row = session.get(Transaction, uuid.UUID(pending))
            successor = session.get(Transaction, uuid.UUID(posted))
            assert row is not None and successor is not None
            assert reconcile.void_pending(session, row, successor=successor)
            session.commit()
        holder.rollback()

    assert _live(migrated_engine) == []
    assert client.get(f"/transactions/{pending}").json()["status"] == "void"
    assert client.get(f"/transactions/{bill}").json()["status"] == "expected"


# --------------------------------------------------------------------------
# The bank row merges into a transfer
# --------------------------------------------------------------------------


def test_a_returned_card_follows_its_row_into_the_transfer(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    """A transfer to savings the person matched, then sent back to review;
    the checking row then merges with the savings row. On the merge the pair
    is certain (a shared counterparty), which the matcher would settle."""
    resp = client.post(
        "/transactions/transfer",
        json={
            "from_account": CHECKING,
            "to_account": SAVINGS,
            "amount": "80.00",
            "date": today().isoformat(),
            "status": "expected",
        },
    )
    assert resp.status_code == 201, resp.text
    planned = resp.json()["id"]
    out_row = _bank(client, migrated_engine, payee="TRANSFER TO SAVINGS")
    in_row = _bank(
        client, migrated_engine, "80.00", account=SAVINGS, payee="TRANSFER FROM CHECKING"
    )
    resp = client.post("/matching/match", json={"expected_id": planned, "posted_id": out_row})
    assert resp.status_code == 200, resp.text
    bill = _send_to_review(client, migrated_engine, out_row)

    resp = client.post(
        "/matching/confirm-transfer", json={"outgoing_id": out_row, "incoming_id": in_row}
    )
    assert resp.status_code == 200, resp.text
    merged = str(resp.json()["merged_transaction_id"])

    _assert_returned_card(client, migrated_engine, bill, merged, via="transfer.merge")
