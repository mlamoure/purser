# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""A register row carries its open transfer card (#1491, decision 417).

``GET /transactions`` fills ``transfer_card`` from the stored transfer_pair
cards the matching pass keeps (decision 102), in the candidate list's shape,
so a register no longer reads the whole candidate list to draw its rows.
A carded row reads exactly as the candidate list's entry for its pair; the
pairs the list still offers but no open card stands for (decision 417's
list) carry none.

Synthetic data only. Dates are offsets from the pinned day, which the card
window is measured from.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.conftest import PinnedClock
from tests.test_recommend_fed_transfer import CHECKING as FED_CHECKING
from tests.test_recommend_fed_transfer import IN, OUT, _entered, _sync
from tests.test_transfer_pair_suggestions import (
    CARD,
    CHECKING,
    SAVINGS,
    _pair,
    _pass,
    seeded,  # noqa: F401 (fixture re-export)
)


def _rows(client: TestClient, account: str, **params: Any) -> dict[str, dict[str, Any]]:
    response = client.get(
        "/transactions",
        params={"account": account, "limit": 200, "status": ["pending", "posted"], **params},
    )
    assert response.status_code == 200, response.text
    return {row["id"]: row for row in response.json()["items"]}


def _candidates(client: TestClient) -> list[dict[str, Any]]:
    response = client.get("/matching/transfer-candidates")
    assert response.status_code == 200, response.text
    return list(response.json())


def _cards(client: TestClient, *accounts: str) -> dict[str, dict[str, Any]]:
    """{row id: its transfer_card} for the rows that carry one."""
    return {
        row_id: row["transfer_card"]
        for account in accounts
        for row_id, row in _rows(client, account).items()
        if row["transfer_card"] is not None
    }


def _categorize(client: TestClient, tx_id: str, category: str = "expenses.utilities") -> None:
    response = client.patch(f"/transactions/{tx_id}", json={"category": category})
    assert response.status_code == 200, response.text


def test_a_carded_row_reads_as_the_candidate_list_entry(
    admin_client: TestClient, migrated_engine: Engine, seeded: dict[str, str]
) -> None:
    to_card = _pair(admin_client, migrated_engine, "120.00", 6, 5)
    to_savings = _pair(admin_client, migrated_engine, "75.10", 12, 10, to=SAVINGS)
    _pass()

    cards = _cards(admin_client, CHECKING, CARD, SAVINGS)
    listed = {(c["outgoing_id"], c["incoming_id"]): c for c in _candidates(admin_client)}
    assert set(cards) == {*to_card, *to_savings}
    for row_id, card in cards.items():
        assert card == listed[(card["outgoing_id"], card["incoming_id"])]
        assert row_id in (card["outgoing_id"], card["incoming_id"])
        assert card["suggestion_id"] is not None
    assert cards[to_card[0]]["incoming_account_name"] == "Rewards"
    assert cards[to_card[1]]["outgoing_account_name"] == "Everyday"


def test_a_corrected_row_keeps_its_card(
    admin_client: TestClient, migrated_engine: Engine, seeded: dict[str, str]
) -> None:
    """The card names the row by its correction root; the replacement the
    categorize step writes still carries it, and the other side's row is
    the one its bank line is on now."""
    out_id, in_id = _pair(admin_client, migrated_engine, "64.00", 4, 3)
    _pass()
    _categorize(admin_client, out_id)

    cards = _cards(admin_client, CHECKING, CARD)
    listed = _candidates(admin_client)
    assert len(listed) == 1 and set(cards) == {out_id, in_id}
    assert cards[out_id] == cards[in_id] == listed[0]


def test_the_nearest_of_two_live_cards_is_the_row_s(
    admin_client: TestClient, migrated_engine: Engine, seeded: dict[str, str]
) -> None:
    """Decision 205 lists every fit: one checking row can have two open
    cards. The row shows the smaller date gap."""
    out_id, near = _pair(admin_client, migrated_engine, "310.00", 10, 9)
    _, far = _pair(admin_client, migrated_engine, "310.00", 30, 7, to=SAVINGS)
    _pass()
    open_cards = [
        c
        for c in admin_client.get("/suggestions", params={"kind": "transfer_pair"}).json()
        if c["kind"] == "transfer_pair"
    ]
    naming_out = [
        c for c in open_cards if out_id in (c["draft"]["outgoing_id"], c["draft"]["incoming_id"])
    ]
    assert len(naming_out) >= 2, open_cards

    card = _cards(admin_client, CHECKING)[out_id]
    assert (card["outgoing_id"], card["incoming_id"], card["date_gap_days"]) == (out_id, near, 1)
    assert _cards(admin_client, SAVINGS)[far]["incoming_id"] == far


def test_the_rows_that_lose_their_inline_recommendation(
    admin_client: TestClient, migrated_engine: Engine, seeded: dict[str, str]
) -> None:
    """Decision 417's list: pairs the candidate list still offers but no
    open card stands for carry no ``transfer_card``. (The one-row join to an
    entered scheduled transfer, decision 404, is the next test.)"""
    carded = _pair(admin_client, migrated_engine, "11.00", 3, 2)
    bank_pending = _pair(admin_client, migrated_engine, "22.00", 3, 2, out_status="pending")
    both_filed = _pair(admin_client, migrated_engine, "33.00", 4, 3)
    snoozed = _pair(admin_client, migrated_engine, "44.00", 5, 4)
    older = _pair(admin_client, migrated_engine, "55.00", 70, 68)
    _categorize(admin_client, both_filed[0])
    _categorize(admin_client, both_filed[1], "expenses.utilities")
    _pass()
    since = _pair(admin_client, migrated_engine, "66.00", 2, 1)
    cards_now = admin_client.get("/suggestions", params={"kind": "transfer_pair"}).json()
    (snoozed_card,) = [
        c for c in cards_now if snoozed[0] in (c["draft"]["outgoing_id"], c["draft"]["incoming_id"])
    ]
    response = admin_client.post(
        f"/suggestions/{snoozed_card['id']}/decide", json={"decision": "snooze"}
    )
    assert response.status_code == 200, response.text

    listed = {frozenset((c["outgoing_id"], c["incoming_id"])) for c in _candidates(admin_client)}
    losing = {
        "bank pending": bank_pending,
        "both filed under a category (401)": both_filed,
        "snoozed": snoozed,
        "older than the card window": older,
        "since the last pass": since,
    }
    # Every one is still a candidate (Find transfer lists it) ...
    assert all(frozenset(pair) in listed for pair in losing.values()), losing
    # ... and only the carded pair's rows carry a card.
    assert set(_cards(admin_client, CHECKING, CARD)) == set(carded)


def test_a_join_to_an_entered_scheduled_transfer_is_no_row_card(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    pinned_clock: PinnedClock,
) -> None:
    """Decision 404: with both bank rows in, the entered transfer's one-row
    joins are candidates but have no card; the two bank rows' pair card is
    on both bank rows, and the entered transfer carries none."""
    harness, connection_id, _ = _entered(client, monkeypatch)
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))
    _sync(harness, connection_id, [OUT], [IN])

    rows = _rows(client, FED_CHECKING)
    transfer = next(r for r in rows.values() if r["is_transfer"])
    bank = [r for r in rows.values() if not r["is_transfer"]]
    joins = [
        c for c in _candidates(client) if transfer["id"] in (c["outgoing_id"], c["incoming_id"])
    ]
    assert joins, "the entered transfer's joins are still candidates"
    assert transfer["transfer_card"] is None
    assert [r["transfer_card"] is not None for r in bank] == [True]


def test_withholding_leaves_out_the_card_s_bank_texts_and_amount(
    admin_client: TestClient, migrated_engine: Engine, seeded: dict[str, str]
) -> None:
    out_id, _ = _pair(admin_client, migrated_engine, "87.00", 3, 2)
    _pass()
    response = admin_client.post("/tokens", json={"name": "card-reader", "scopes": ["read"]})
    assert response.status_code == 201, response.text
    bearer = {"Authorization": f"Bearer {response.json()['token']}"}
    response = admin_client.get(
        "/transactions",
        params={"account": CHECKING, "withhold": "description,amount"},
        headers=bearer,
    )
    assert response.status_code == 200, response.text
    (row,) = [r for r in response.json()["items"] if r["id"] == out_id]
    card = row["transfer_card"]
    assert uuid.UUID(card["suggestion_id"])
    assert {"outgoing_description", "incoming_description", "amount"}.isdisjoint(card)
    assert "87.00" not in response.text and "EXAMPLE BANK WEB DEBIT" not in response.text


def test_find_transfer_reads_one_row_s_pairs_over_its_whole_history(
    admin_client: TestClient, migrated_engine: Engine, seeded: dict[str, str]
) -> None:
    """Decision 417's Find transfer: an older row's pairs, read for that row
    alone, are exactly the whole list's pairs that name it."""
    older = _pair(admin_client, migrated_engine, "515.00", 200, 198)
    _pair(admin_client, migrated_engine, "515.00", 400, 399, to=SAVINGS)
    other = _pair(admin_client, migrated_engine, "12.34", 90, 89)
    _pass()
    whole = _candidates(admin_client)
    for row_id in (*older, *other):
        response = admin_client.get("/matching/transfer-candidates", params={"transaction": row_id})
        assert response.status_code == 200, response.text
        assert response.json() == [
            c for c in whole if row_id in (c["outgoing_id"], c["incoming_id"])
        ], row_id
        assert response.json(), row_id
    assert _cards(admin_client, CHECKING, CARD, SAVINGS) == {}
    response = admin_client.get(
        "/matching/transfer-candidates", params={"transaction": str(uuid.uuid4())}
    )
    assert response.status_code == 404, response.text


def test_a_card_whose_other_side_is_gone_is_not_shown(
    admin_client: TestClient, migrated_engine: Engine, seeded: dict[str, str]
) -> None:
    """Until the next pass withdraws it, an open card can name a row that is
    no longer live: the row shows no recommendation for it."""
    from sqlalchemy import text

    out_id, in_id = _pair(admin_client, migrated_engine, "42.00", 4, 3)
    _pass()
    assert _cards(admin_client, CHECKING)[out_id]["incoming_id"] == in_id
    with migrated_engine.begin() as conn:
        # Merged away by a path that left the card open (the card's own
        # paths withdraw it): the other side is void and superseded.
        target = conn.execute(
            text(
                "INSERT INTO transactions (date, status, origin) "
                "VALUES (CURRENT_DATE, 'expected', 'system') RETURNING id"
            )
        ).scalar_one()
        conn.execute(
            text("UPDATE transactions SET status = 'void', superseded_by = :t WHERE id = :i"),
            {"t": target, "i": in_id},
        )
    still_open = admin_client.get("/suggestions", params={"kind": "transfer_pair"}).json()
    assert [c for c in still_open if in_id in c["draft"].values()]
    assert out_id not in _cards(admin_client, CHECKING)
