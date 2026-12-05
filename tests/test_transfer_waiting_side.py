"""A bank row that arrives for a transfer's waiting side is merged by amount
and date, not by wording (issue #1110, DESIGN decision 196).

A transfer can wait for its other side: a rule or the AI turned a checking
row into a transfer to the card, a person converted one, or typed the
transfer. When the card's own row arrives with exactly that side's amount,
inside the transfer window, it is merged into the waiting side whatever its
text says, on its own when it is the only fit both ways and matching is
"when certain"; otherwise a recommendation (a ``transfer_pair`` card naming
the transfer and the row). Up to 7 days away it is only a recommendation.

Synthetic data only.
"""

from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from tests.test_auto_match import _recommend
from tests.test_matching import _imported
from tests.test_transfer_category_agnostic import _categorize_by
from tests.test_transfer_link_window import _merged_into
from tests.test_transfer_pair_suggestions import (
    CARD,
    CHECKING,
    SAVINGS,
    _ago,
    _candidates,
    _cards,
    _categorize_pass,
    _categorize_rule,
    _decide,
    _head,
    _pass,
    _rebuild,
    _stored_balance,
    seeded,  # noqa: F401 (fixture)
)

THANKS = "THANK YOU"  # the card's side: no transfer word, no account name
HOW = ["rule", "person", "typed"]


def _waiting(client: TestClient, engine: Engine, how: str, amount: str, days_ago: int) -> str:
    """A transfer checking -> card of ``amount`` whose card side waits for
    the bank's row, made the way ``how`` says; its id."""
    if how == "typed":
        resp = client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": CARD,
                "amount": amount,
                "date": _ago(days_ago).isoformat(),
                "status": "posted",
            },
        )
        assert resp.status_code == 201, resp.text
        return str(resp.json()["id"])
    row = _imported(client, engine, CHECKING, f"-{amount}", _ago(days_ago), payee="CARD AUTOPAY")
    if how == "rule":
        _categorize_rule(client, "card autopay", f"[{CARD}]")
        _categorize_pass()
    else:
        resp = client.patch(f"/transactions/{row}", json={"category": f"[{CARD}]"})
        assert resp.status_code == 200, resp.text
    head = _head(row)
    assert client.get(f"/transactions/{head}").json()["is_transfer"] is True
    return head


def _card_pairs(client: TestClient) -> list[set[str]]:
    return [
        {c["draft"]["outgoing_id"], c["draft"]["incoming_id"]}
        for c in _cards(client, status="open")
    ]


def _absorbed_events(engine: Engine) -> list[dict[str, Any]]:
    from purser import crypto

    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT payload_enc FROM events WHERE type = 'transfer.absorbed' ORDER BY at")
        ).scalars()
        return [crypto.decrypt_json(bytes(r)) for r in rows]


@pytest.mark.parametrize("how", HOW)
def test_the_cards_own_row_joins_the_waiting_side_whatever_its_text(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    how: str,
) -> None:
    """The #1110 case: the card counted 500.00 for one 250.00 payment."""
    transfer = _waiting(client, migrated_engine, how, "250.00", 4)
    row = _imported(client, migrated_engine, CARD, "250.00", _ago(2), payee=THANKS)

    assert _pass()["transfers_absorbed"] == 1
    assert _merged_into(migrated_engine, row) == transfer
    _rebuild()
    assert _stored_balance(client, seeded[CARD]) == Decimal("250.00")
    (event,) = _absorbed_events(migrated_engine)
    assert event["signal"] == "amount"
    assert _cards(client, status="open") == []


@pytest.mark.parametrize(
    ("gap", "absorbed", "offered"), [(0, 1, 0), (5, 1, 0), (6, 0, 1), (7, 0, 1), (8, 0, 0)]
)
def test_inside_the_window_it_joins_up_to_7_days_it_is_offered(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    gap: int,
    absorbed: int,
    offered: int,
) -> None:
    transfer = _waiting(client, migrated_engine, "person", "120.00", 10)
    row = _imported(client, migrated_engine, CARD, "120.00", _ago(10 - gap), payee=THANKS)
    assert _pass()["transfers_absorbed"] == absorbed
    assert _card_pairs(client) == ([{transfer, row}] if offered else [])


@pytest.mark.parametrize("order", ["near_first", "far_first"])
def test_two_rows_for_one_waiting_side_are_two_cards(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    order: str,
) -> None:
    """Whichever was created first, two fitting rows are two
    recommendations; nothing joins on its own."""
    transfer = _waiting(client, migrated_engine, "rule", "80.00", 6)
    days = [5, 2] if order == "near_first" else [2, 5]
    rows = [_imported(client, migrated_engine, CARD, "80.00", _ago(d), payee=THANKS) for d in days]
    assert _pass()["transfers_absorbed"] == 0
    assert sorted(map(sorted, _card_pairs(client))) == sorted(sorted([transfer, r]) for r in rows)


def test_one_row_for_two_waiting_sides_is_two_cards(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    first = _waiting(client, migrated_engine, "typed", "90.00", 6)
    second = _waiting(client, migrated_engine, "typed", "90.00", 3)
    row = _imported(client, migrated_engine, CARD, "90.00", _ago(4), payee=THANKS)
    assert _pass()["transfers_absorbed"] == 0
    assert sorted(map(sorted, _card_pairs(client))) == sorted(
        sorted([t, row]) for t in (first, second)
    )


def test_a_row_categorized_by_hand_is_offered_not_joined(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    transfer = _waiting(client, migrated_engine, "typed", "64.00", 5)
    row = _imported(client, migrated_engine, CARD, "64.00", _ago(3), payee="EXAMPLE STORE")
    head = _categorize_by(client, row, "human", category="expenses.utilities")
    assert _pass()["transfers_absorbed"] == 0
    assert _card_pairs(client) == [{transfer, head}]


def test_under_recommend_it_is_a_card_and_accepting_it_joins(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """Under Recommend every join waits for approval, the transfer word
    included (decision 186's exception for absorbs goes, decision 196)."""
    _recommend(client)
    transfer = _waiting(client, migrated_engine, "typed", "250.00", 4)
    row = _imported(client, migrated_engine, CARD, "250.00", _ago(2), payee="PAYMENT THANK YOU")
    assert _pass()["transfers_absorbed"] == 0
    _rebuild()
    assert _stored_balance(client, seeded[CARD]) == Decimal("500.00")  # until approved
    (card,) = _cards(client, status="open")
    accepted = _decide(client, card["id"], decision="accept")
    assert accepted.status_code == 200, accepted.text
    assert _merged_into(migrated_engine, row) == transfer
    _rebuild()
    assert _stored_balance(client, seeded[CARD]) == Decimal("250.00")
    assert _cards(client, status="open") == []


def test_confirm_transfer_joins_a_row_to_a_waiting_side_whatever_the_dates(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    transfer = _waiting(client, migrated_engine, "typed", "33.00", 20)
    row = _imported(client, migrated_engine, CARD, "33.00", _ago(2), payee=THANKS)
    resp = client.post(
        "/matching/confirm-transfer", json={"outgoing_id": transfer, "incoming_id": row}
    )
    assert resp.status_code == 200, resp.text
    assert _merged_into(migrated_engine, row) == transfer


def test_not_a_transfer_and_unlink_are_remembered(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    rejected_side = _waiting(client, migrated_engine, "typed", "71.00", 30)
    rejected = _imported(client, migrated_engine, CARD, "71.00", _ago(24), payee=THANKS)
    resp = client.post(
        "/matching/transfer-candidates/reject",
        json={"outgoing_id": rejected_side, "incoming_id": rejected},
    )
    assert resp.status_code == 200, resp.text

    joined_side = _waiting(client, migrated_engine, "typed", "72.00", 4)
    joined = _imported(client, migrated_engine, CARD, "72.00", _ago(2), payee=THANKS)
    assert _pass()["transfers_absorbed"] == 1
    assert _merged_into(migrated_engine, rejected) is None
    assert _merged_into(migrated_engine, joined) == joined_side
    unlinked = client.post(f"/transactions/{joined_side}/unlink-transfer")
    assert unlinked.status_code == 200, unlinked.text
    assert _pass()["transfers_absorbed"] == 0
    assert _card_pairs(client) == []
    assert all(
        {rejected_side, rejected} != {c["outgoing_id"], c["incoming_id"]}
        for c in _candidates(client)
    )


def test_a_row_on_another_account_never_joins(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    _waiting(client, migrated_engine, "typed", "55.00", 4)
    row = _imported(client, migrated_engine, SAVINGS, "55.00", _ago(2), payee=THANKS)
    assert _pass()["transfers_absorbed"] == 0
    assert _merged_into(migrated_engine, row) is None


# --------------------------------------------------------------------------
# Review of #1112: the only fit is judged over both kinds of partner
# --------------------------------------------------------------------------


def test_a_row_with_a_waiting_side_and_a_bank_row_inside_the_window_is_two_cards(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """P1: the card's row fits a waiting side and a one-sided savings row
    inside the window. Two candidates: nothing joins or links on its own,
    both are offered."""
    transfer = _waiting(client, migrated_engine, "person", "250.00", 3)
    row = _imported(client, migrated_engine, CARD, "250.00", _ago(4), payee=THANKS)
    savings = _imported(
        client, migrated_engine, SAVINGS, "-250.00", _ago(5), payee="TRANSFER TO REWARDS"
    )
    stats = _pass()
    assert (stats["transfers_absorbed"], stats["transfers_auto_linked"]) == (0, 0)
    assert sorted(map(sorted, _card_pairs(client))) == sorted(
        [sorted([transfer, row]), sorted([savings, row])]
    )


def test_a_band_join_never_hides_a_pair_inside_the_window(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """P2: the card's row is 6 days from a waiting side (the band) and 1 day
    from a savings row (inside the window): the window's pair is offered;
    the band join takes only what the window left."""
    _waiting(client, migrated_engine, "person", "60.00", 8)
    row = _imported(client, migrated_engine, CARD, "60.00", _ago(2), payee=THANKS)
    savings = _imported(client, migrated_engine, SAVINGS, "-60.00", _ago(3), payee="WEB DEBIT")
    _pass()
    assert _card_pairs(client) == [{savings, row}]
    assert [{c["outgoing_id"], c["incoming_id"]} for c in _candidates(client)] == [{savings, row}]


def test_a_rule_naming_the_card_with_two_checking_rows_for_one_card_row_waits(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """P3a: a categorize rule says two checking rows are transfers to the
    card, and one card row sits between them. The card row has two exact
    candidates: the rule's answers wait and both pairs are offered."""
    first = _imported(client, migrated_engine, CHECKING, "-70.00", _ago(10), payee="CARD AUTOPAY")
    second = _imported(client, migrated_engine, CHECKING, "-70.00", _ago(8), payee="CARD AUTOPAY")
    card = _imported(client, migrated_engine, CARD, "70.00", _ago(9), payee=THANKS)
    _categorize_rule(client, "card autopay", f"[{CARD}]")
    _categorize_pass()
    assert _merged_into(migrated_engine, card) is None
    assert _head(first) == first and _head(second) == second  # no answer: left as they were
    _pass()
    assert sorted(map(sorted, _card_pairs(client))) == sorted(
        [sorted([first, card]), sorted([second, card])]
    )


def test_a_rule_naming_one_of_two_rows_for_a_waiting_side_waits(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """P3b: two card rows fit one typed transfer's waiting side (two cards).
    A rule answering "[Checking]" for one of them does not choose between
    them: its answer waits and both cards stay."""
    transfer = _waiting(client, migrated_engine, "typed", "80.00", 6)
    one = _imported(client, migrated_engine, CARD, "80.00", _ago(5), payee="CARD PMT ONE")
    two = _imported(client, migrated_engine, CARD, "80.00", _ago(4), payee=THANKS)
    _pass()
    assert len(_card_pairs(client)) == 2
    _categorize_rule(client, "card pmt one", f"[{CHECKING}]")
    _categorize_pass()
    assert _merged_into(migrated_engine, one) is None
    _pass()
    assert sorted(map(sorted, _card_pairs(client))) == sorted(
        [sorted([transfer, one]), sorted([transfer, two])]
    )


def test_the_join_card_says_both_rows_count_until_it_is_decided(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    _recommend(client)
    _waiting(client, migrated_engine, "typed", "250.00", 4)
    _imported(client, migrated_engine, CARD, "250.00", _ago(2), payee=THANKS)
    _pass()
    (card,) = _cards(client, status="open")
    assert "both count" in str(card).lower()


# --------------------------------------------------------------------------
# Review of #1112, round 2: a machine answer judges with the pass's own fits
# --------------------------------------------------------------------------


@pytest.mark.parametrize("beside", ["rejected", "other_currency", "held"])
def test_a_rule_with_one_real_counterpart_applies_beside_a_row_that_is_no_candidate(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    beside: str,
) -> None:
    """A "[Card]" rule for a checking row whose card row is the next day. A
    savings row of the same amount beside them is no candidate for the pass
    (a pair the person marked "not a transfer", another currency, a row held
    for an expected brokerage transfer), so it is no second fit either: the
    rule's answer merges the pair."""
    out_id = _imported(
        client, migrated_engine, CHECKING, "-78.00", _ago(4), payee="EXAMPLE BANK WEB DEBIT"
    )
    card = _imported(client, migrated_engine, CARD, "78.00", _ago(3), payee=THANKS)
    if beside == "rejected":
        savings = _imported(client, migrated_engine, SAVINGS, "78.00", _ago(3), payee="DEPOSIT")
        resp = client.post(
            "/matching/transfer-candidates/reject",
            json={"outgoing_id": out_id, "incoming_id": savings},
        )
        assert resp.status_code == 200, resp.text
    elif beside == "other_currency":
        resp = client.post(
            "/accounts",
            json={"name": "Euro", "type": "savings", "path": "assets.euro", "currency": "EUR"},
        )
        assert resp.status_code == 201, resp.text
        _imported(
            client,
            migrated_engine,
            "assets.euro",
            "78.00",
            _ago(3),
            payee="DEPOSIT",
            currency="EUR",
        )
    else:
        expected = client.post(
            "/transactions/transfer",
            json={
                "from_account": "assets.brokerage",
                "to_account": SAVINGS,
                "amount": "78.00",
                "date": _ago(3).isoformat(),
                "status": "expected",
            },
        )
        assert expected.status_code == 201, expected.text
        _imported(client, migrated_engine, SAVINGS, "78.00", _ago(3), payee="DEPOSIT")
        assert client.post("/matching/run").status_code == 200
    _categorize_rule(client, "example bank web debit", f"[{CARD}]")
    _categorize_pass()
    assert _merged_into(migrated_engine, card) is not None
