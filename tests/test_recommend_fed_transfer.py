"""Recommend: an entered scheduled transfer between two fed accounts paid at
exactly its amount gets one card (#1470, decision 404). The other account is
a credit card: both accounts send their own rows. (A loan or property
follows its balance and sends none for a transfer, decision 406; its case
is in ``tests/test_loan_transfer_side``.)

Under When certain the waiting-side join absorbs each account's bank row
into the entered (pending) transfer. Under Recommend the join settles
nothing on its own; every pairing it would have made is a card instead.
Synthetic data only; dates in June 2026 as in
``tests/test_schedule_transfer_signal``.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser import due_entries
from tests.conftest import PinnedClock
from tests.test_schedule_transfer_signal import _june_instance, _transfer_schedule
from tests.test_transfers import SETUP_TOKEN, Harness, _epoch

CHECKING = "assets.checking"
CARD = "liabilities.example_card"
OUT = {
    "id": "chk-out",
    "posted": _epoch(20),
    "amount": "-482.04",
    "description": "EXAMPLE AUTO FINANCE PMT",
}
IN = {"id": "loan-in", "posted": _epoch(21), "amount": "482.04", "description": "PAYMENT RECEIVED"}


def _payload(checking: list[dict[str, Any]], loan: list[dict[str, Any]]) -> dict[str, Any]:
    """Checking and the card issuer report their rows."""
    chk = {
        "id": "chk",
        "name": "Example Checking",
        "currency": "USD",
        "org": {"name": "Example Financial"},
        "balance": str(sum((Decimal(r["amount"]) for r in checking), Decimal(0))),
        "transactions": checking,
    }
    lender = {
        "id": "loan",
        "name": "Example Auto Loan",
        "currency": "USD",
        "org": {"name": "Example Financial"},
        "transactions": loan,
    }
    return {"errors": [], "accounts": [chk, lender]}


def _entered(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> tuple[Harness, str, str]:
    harness = Harness(client, monkeypatch)
    response = client.put("/config", json={"auto_match": "recommend"})
    assert response.status_code == 200, response.text
    harness.use_payload(_payload([], []))
    response = client.post("/connections", json={"setup_token": SETUP_TOKEN})
    assert response.status_code == 201, response.text
    connection_id = response.json()["id"]
    harness.sync(connection_id)
    for external_id, path, kind in (("chk", CHECKING, "checking"), ("loan", CARD, "credit_card")):
        response = client.post(
            f"/connections/{connection_id}/map",
            json={
                "external_id": external_id,
                "create": {"name": external_id, "type": kind, "path": path},
            },
        )
        assert response.status_code == 200, response.text
    schedule_id = _transfer_schedule(
        client,
        name=None,
        payee="Example Auto Finance",
        counterparty_account=CARD,
        amount="-482.04",
        autopost_policy="auto_post",
    )
    expected_id = _june_instance(schedule_id)
    due_entries.run_job()
    return harness, connection_id, expected_id


def _rows(client: TestClient, account: str) -> list[tuple[str, str, str | None]]:
    items = client.get("/transactions", params={"account": account}).json()["items"]
    return sorted(
        (r["amount"], r["status"], r["transfer_account_path"] or r["category_path"]) for r in items
    )


def _sync(harness: Harness, connection_id: str, checking: list[Any], loan: list[Any]) -> None:
    harness.use_payload(_payload(checking, loan))
    harness.sync(connection_id)
    assert harness.client.post("/matching/run").status_code == 200


def _cards(client: TestClient) -> list[dict[str, Any]]:
    return list(client.get("/suggestions").json())


def _decide(client: TestClient, card: dict[str, Any], decision: str) -> None:
    response = client.post(f"/suggestions/{card['id']}/decide", json={"decision": decision})
    assert response.status_code == 200, response.text
    assert client.post("/matching/run").status_code == 200


def _status(engine: Engine, tx_id: str) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text("SELECT status FROM transactions WHERE id = :t"), {"t": tx_id}
            ).scalar_one()
        )


DOUBLE = (
    [("-482.0400", "pending", CARD), ("-482.0400", "posted", "expenses.uncategorized")],
    [("482.0400", "pending", CHECKING), ("482.0400", "posted", "income.uncategorized")],
)
ONCE = ([("-482.0400", "posted", CARD)], [("482.0400", "posted", CHECKING)])


@pytest.mark.parametrize("order", ["checking_first", "lender_first", "together"])
def test_one_card_and_accepting_it_counts_the_payment_once(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    order: str,
) -> None:
    harness, connection_id, expected_id = _entered(client, monkeypatch)
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))
    if order == "checking_first":
        _sync(harness, connection_id, [OUT], [])
        # Alone, the bank row is a card to join the entered transfer.
        assert [c["kind"] for c in _cards(client)] == ["transfer_pair"]
    elif order == "lender_first":
        _sync(harness, connection_id, [], [IN])
    _sync(harness, connection_id, [OUT], [IN])
    assert (_rows(client, CHECKING), _rows(client, CARD)) == DOUBLE

    (card,) = _cards(client)
    assert card["kind"] == "transfer_pair"
    _decide(client, card, "accept")

    assert _cards(client) == []
    assert (_rows(client, CHECKING), _rows(client, CARD)) == ONCE
    # The occurrence is that transfer, settled by both bank rows.
    assert _status(migrated_engine, expected_id) == "posted"


def test_reject_changes_nothing(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    harness, connection_id, expected_id = _entered(client, monkeypatch)
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))
    _sync(harness, connection_id, [OUT], [IN])
    (card,) = _cards(client)
    _decide(client, card, "reject")
    # The next import: neither row comes back as a card of its own.
    _sync(harness, connection_id, [OUT], [IN])

    assert _cards(client) == []
    assert (_rows(client, CHECKING), _rows(client, CARD)) == DOUBLE
    assert _status(migrated_engine, expected_id) == "pending"


def test_a_join_accepted_before_the_lender_s_row_still_ends_once(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    """The bank row's own join card, accepted before the other row came:
    the other row is then a card to join the transfer's other side."""
    harness, connection_id, _ = _entered(client, monkeypatch)
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))
    _sync(harness, connection_id, [OUT], [])
    (card,) = _cards(client)
    _decide(client, card, "accept")
    _sync(harness, connection_id, [OUT], [IN])
    (card,) = _cards(client)
    _decide(client, card, "accept")

    assert _cards(client) == []
    assert (_rows(client, CHECKING), _rows(client, CARD)) == ONCE


def test_two_occurrences_the_earlier_is_settled(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    """Two entered occurrences the pair fits: the earlier takes it, whatever
    order the database returns them in (decision 214)."""
    harness, connection_id, first_id = _entered(client, monkeypatch)
    second = _transfer_schedule(
        client,
        name=None,
        payee="Example Auto Finance",
        counterparty_account=CARD,
        amount="-482.04",
        autopost_policy="auto_post",
        day=21,
    )
    second_id = _june_instance(second, day=21)
    due_entries.run_job()
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))
    _sync(harness, connection_id, [OUT], [IN])
    pair = next(
        c
        for c in _cards(client)
        if "(2026-06-21)" in c["headline"] and "chk (2026-06-20)" in c["headline"]
    )
    _decide(client, pair, "accept")

    assert _status(migrated_engine, first_id) == "posted"
    assert _status(migrated_engine, second_id) == "pending"
