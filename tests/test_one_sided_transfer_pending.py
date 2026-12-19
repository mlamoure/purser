"""A hand-made transfer with a bank feed on one side only is recorded pending
(issue #1186, DESIGN decision 223).

A cash withdrawal to an account with no feed cannot wait for the bank as an
``expected`` row: the matcher would settle it against the fed account's
one-sided row and the other account would never get its side. Recorded
``pending`` it counts on both accounts at once, and the fed account's bank
row joins it by the waiting-side rule (decision 196): exactly the side's
amount, inside the one-off entry window, the only fit both ways, on its own under
"when certain". Under "recommend", and when the fit is not the only one both
ways, nothing joins on its own and each fit is a ``transfer_pair`` card:
accepting it absorbs the bank row and posts the transfer, rejecting it is
remembered. The card does not wait for the transfer to be posted: a
hand-made transfer is not a bank pending row, and nothing re-posts it. A
bank row that is itself still pending waits, as every pair with one does.

Synthetic data only; dates come from the pinned clock.
"""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from tests.test_auto_match import _recommend
from tests.test_hand_entry_settlement import _connect
from tests.test_matching import _imported
from tests.test_transfer_pair_suggestions import (
    CHECKING,
    SAVINGS,
    _ago,
    _candidates,
    _cards,
    _decide,
    _pass,
    _rebuild,
    _stored_balance,
    seeded,  # noqa: F401 (fixture)
)

ATM = "ATM WITHDRAWAL 0042"  # the bank's text: no transfer word, no account name


def _withdrawal(client: TestClient, amount: str, days_ago: int, status: str = "pending") -> str:
    """A transfer typed by hand from checking (fed) to the reserve account
    (no feed); its id."""
    resp = client.post(
        "/transactions/transfer",
        json={
            "from_account": CHECKING,
            "to_account": SAVINGS,
            "amount": amount,
            "date": _ago(days_ago).isoformat(),
            "status": status,
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _row(engine: Engine, tx_id: str) -> tuple[str, str | None]:
    with engine.connect() as conn:
        status, superseded_by = conn.execute(
            text("SELECT status, superseded_by::text FROM transactions WHERE id = :id"),
            {"id": tx_id},
        ).one()
    return str(status), superseded_by


def _offered(client: TestClient) -> list[set[str]]:
    """The joins the register's candidate list offers."""
    return [{c["outgoing_id"], c["incoming_id"]} for c in _candidates(client)]


def _card_pairs(client: TestClient) -> list[set[str]]:
    return [
        {c["draft"]["outgoing_id"], c["draft"]["incoming_id"]}
        for c in _cards(client, status="open")
    ]


def _events(engine: Engine, type_: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM events WHERE type = :t"), {"t": type_}
            ).scalar_one()
        )


def test_expected_is_refused_and_the_words_say_pending(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
) -> None:
    _connect(CHECKING)
    resp = client.post(
        "/transactions/transfer",
        json={
            "from_account": CHECKING,
            "to_account": SAVINGS,
            "amount": "60.00",
            "date": _ago(0).isoformat(),
            "status": "expected",
        },
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == (
        "Only Everyday's bank sends a row for this transfer, so this can't wait for the bank. "
        "Record it as pending: it counts on both accounts now, and the bank's row on Everyday "
        "joins it when it arrives."
    )


def test_the_pending_transfer_counts_on_both_accounts_and_the_bank_row_joins_it(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    _connect(CHECKING)
    transfer = _withdrawal(client, "60.00", 3)
    _rebuild()
    assert _stored_balance(client, seeded[CHECKING]) == Decimal("-60.00")
    assert _stored_balance(client, seeded[SAVINGS]) == Decimal("60.00")

    bank_row = _imported(client, migrated_engine, CHECKING, "-60.00", _ago(1), payee=ATM)
    assert _pass()["transfers_absorbed"] == 1

    # The bank's row is void under the transfer, which is posted now; the
    # money is counted once on each account.
    assert _row(migrated_engine, bank_row) == ("void", transfer)
    assert _row(migrated_engine, transfer) == ("posted", None)
    _rebuild()
    assert _stored_balance(client, seeded[CHECKING]) == Decimal("-60.00")
    assert _stored_balance(client, seeded[SAVINGS]) == Decimal("60.00")
    assert _cards(client, status="open") == []


def test_under_recommend_it_is_a_card_and_accepting_it_joins_and_posts(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    _connect(CHECKING)
    _recommend(client)
    transfer = _withdrawal(client, "60.00", 3)
    bank_row = _imported(client, migrated_engine, CHECKING, "-60.00", _ago(1), payee=ATM)

    stats = _pass()
    assert (stats["transfers_absorbed"], stats["transfer_pair_cards_created"]) == (0, 1)
    assert _row(migrated_engine, bank_row) == ("posted", None)
    assert _row(migrated_engine, transfer) == ("pending", None)
    assert _offered(client) == [{transfer, bank_row}]
    (card,) = _cards(client, status="open")
    assert {card["draft"]["outgoing_id"], card["draft"]["incoming_id"]} == {transfer, bank_row}
    assert _events(migrated_engine, "transfer.candidate") == 1
    _rebuild()
    assert _stored_balance(client, seeded[CHECKING]) == Decimal("-120.00")  # until approved

    # Another pass neither makes a second card nor tells the event again.
    assert _pass()["transfer_pair_cards_created"] == 0
    assert len(_cards(client, status="open")) == 1
    assert _events(migrated_engine, "transfer.candidate") == 1

    accepted = _decide(client, card["id"], decision="accept")
    assert accepted.status_code == 200, accepted.text
    # As the automatic absorb does: the bank row void under the transfer,
    # the transfer posted, the money counted once.
    assert _row(migrated_engine, bank_row) == ("void", transfer)
    assert _row(migrated_engine, transfer) == ("posted", None)
    _rebuild()
    assert _stored_balance(client, seeded[CHECKING]) == Decimal("-60.00")
    assert _stored_balance(client, seeded[SAVINGS]) == Decimal("60.00")
    assert _cards(client, status="open") == []
    assert _events(migrated_engine, "transfer.absorbed") == 1


def test_a_person_can_link_it_from_the_register_too(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    _connect(CHECKING)
    _recommend(client)
    transfer = _withdrawal(client, "60.00", 3)
    bank_row = _imported(client, migrated_engine, CHECKING, "-60.00", _ago(1), payee=ATM)
    assert _pass()["transfers_absorbed"] == 0

    resp = client.post(
        "/matching/confirm-transfer", json={"outgoing_id": bank_row, "incoming_id": transfer}
    )
    assert resp.status_code == 200, resp.text
    assert _row(migrated_engine, bank_row) == ("void", transfer)
    assert _row(migrated_engine, transfer) == ("posted", None)
    assert _cards(client, status="open") == []  # its card went with the link


def test_two_fitting_bank_rows_are_two_cards_and_a_rejection_is_remembered(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """Not the only fit both ways: nothing joins on its own under "when
    certain", and each fit is a card (as for any waiting side, decision
    196). "Not a transfer" on one of them is remembered, which leaves the
    other row the only fit: the next pass joins it."""
    _connect(CHECKING)
    transfer = _withdrawal(client, "60.00", 4)
    wrong, right = (
        _imported(client, migrated_engine, CHECKING, "-60.00", _ago(days), payee=ATM)
        for days in (3, 1)
    )

    assert _pass()["transfers_absorbed"] == 0
    assert _row(migrated_engine, transfer) == ("pending", None)
    assert sorted(map(sorted, _card_pairs(client))) == sorted(
        sorted([transfer, r]) for r in (wrong, right)
    )

    (card,) = [
        c
        for c in _cards(client, status="open")
        if wrong in (c["draft"]["outgoing_id"], c["draft"]["incoming_id"])
    ]
    rejected = _decide(client, card["id"], decision="reject")
    assert rejected.status_code == 200, rejected.text

    assert _pass()["transfers_absorbed"] == 1
    assert _row(migrated_engine, right) == ("void", transfer)
    assert _row(migrated_engine, transfer) == ("posted", None)
    assert _row(migrated_engine, wrong) == ("posted", None)  # never offered again
    assert _cards(client, status="open") == []
    assert _offered(client) == []


def test_a_rejected_join_is_not_carded_or_joined_again(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    _connect(CHECKING)
    _recommend(client)
    transfer = _withdrawal(client, "60.00", 3)
    bank_row = _imported(client, migrated_engine, CHECKING, "-60.00", _ago(1), payee=ATM)
    _pass()
    (card,) = _cards(client, status="open")
    assert _decide(client, card["id"], decision="reject").status_code == 200

    # Back on "when certain" the only fit would join on its own: it does not.
    assert client.delete("/config/auto_match").status_code == 200
    stats = _pass()
    assert (stats["transfers_absorbed"], stats["transfer_pair_cards_created"]) == (0, 0)
    assert _row(migrated_engine, bank_row) == ("posted", None)
    assert _row(migrated_engine, transfer) == ("pending", None)
    assert _cards(client, status="open") == []


def test_a_bank_row_that_is_still_pending_waits_for_its_card(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """The bank posts a pending row as a new row, so a card on it would only
    churn: that rule is about the bank's row, and still holds."""
    _connect(CHECKING)
    _recommend(client)
    transfer = _withdrawal(client, "60.00", 3)
    pending_row = _imported(
        client, migrated_engine, CHECKING, "-60.00", _ago(1), payee=ATM, status="pending"
    )

    stats = _pass()
    assert (stats["transfers_absorbed"], stats["transfer_pair_cards_created"]) == (0, 0)
    assert _cards(client, status="open") == []
    assert _offered(client) == [{transfer, pending_row}]  # the register still offers it


def test_a_bank_row_of_another_amount_never_joins(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    _connect(CHECKING)
    transfer = _withdrawal(client, "60.00", 2)
    bank_row = _imported(client, migrated_engine, CHECKING, "-61.00", _ago(1), payee=ATM)

    assert _pass()["transfers_absorbed"] == 0
    assert _row(migrated_engine, bank_row) == ("posted", None)
    assert _row(migrated_engine, transfer) == ("pending", None)
    assert _cards(client, status="open") == []


@pytest.mark.parametrize(("window", "matched"), [(2, False), (8, True)])
def test_mixed_feed_withdrawal_uses_the_hand_entry_window(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    admin_client: TestClient,
    migrated_engine: Engine,
    window: int,
    matched: bool,
) -> None:
    _connect(CHECKING)
    assert admin_client.put("/config", json={"entry_match_days": window}).status_code == 200
    # A gap inside the normal transfer window may be outside the entry window,
    # and a gap outside the normal transfer window may be inside it.
    gap = 4 if window == 2 else 8
    transfer = _withdrawal(client, "60.00", gap)
    bank = _imported(client, migrated_engine, CHECKING, "-60.00", _ago(0), payee=ATM)
    assert ({transfer, bank} in _offered(client)) is matched
    assert _pass()["transfers_absorbed"] == int(matched)
    assert _row(migrated_engine, transfer)[0] == ("posted" if matched else "pending")
