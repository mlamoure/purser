"""A transfer into a loan whose feed reports its balance never waits for the
lender's own row (#1475). The paying account's bank row is the whole
transfer, as for an account with no feed (#1299); the loan follows the
lender's balance (decision 390) and the lender's payment rows land in
Balance adjustments (decision 403). Synthetic data only; June 2026 dates as
in ``tests/test_transfer_occurrence_variation``."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.conftest import PinnedClock
from tests.test_schedule_transfer_signal import _june_instance, _transfer_schedule
from tests.test_transfer_occurrence_variation import (
    CHECKING,
    LOAN,
    PAYEE,
    _balance,
    _checking_row,
    _decide,
    _entered_loan_payment,
    _match_cards,
    _rows,
    _run,
    _status,
)
from tests.test_transfers import SETUP_TOKEN, Harness, _epoch

START = Decimal("-20000.00")

# What the lender sends for a 482.04 payment of which 431.85 is principal.
LENDERS: dict[str, list[dict[str, Any]]] = {
    "split": [
        {"id": "l-p", "posted": _epoch(21), "amount": "431.85", "description": "PRINCIPAL"},
        {"id": "l-i", "posted": _epoch(21), "amount": "50.19", "description": "INTEREST"},
    ],
    "one_row": [{"id": "l-1", "posted": _epoch(21), "amount": "PAID", "description": "PAYMENT"}],
    "balance_only": [],
}


@pytest.fixture
def _after_loan_payment(pinned_clock: PinnedClock) -> None:
    # Set the clock before creating the schedule. The June 20 payment is
    # seeded by hand and the lender reports it on June 21.
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))


def _payload(checking: list[dict[str, Any]], loan: list[dict[str, Any]], balance: Decimal) -> dict:
    return {
        "errors": [],
        "accounts": [
            {
                "id": "chk",
                "name": "Example Checking",
                "currency": "USD",
                "org": {"name": "Example Financial"},
                "balance": str(sum((Decimal(r["amount"]) for r in checking), Decimal(0))),
                "transactions": checking,
            },
            {
                "id": "loan",
                "name": "Example Auto Loan",
                "currency": "USD",
                "org": {"name": "Example Financial"},
                "balance": str(balance),
                "transactions": loan,
            },
        ],
    }


def _lender(kind: str, paid: str) -> list[dict[str, Any]]:
    return [r | {"amount": paid} if r["amount"] == "PAID" else r for r in LENDERS[kind]]


def _setup(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, policy: str
) -> tuple[Harness, str, str]:
    """Checking and a loan, both fed; the June occurrence of a 482.04 loan
    payment, entered (``auto_post``) or waiting for its bank row
    (``wait_for_match``)."""
    if policy == "auto_post":
        return _entered_loan_payment(client, monkeypatch, loan_fed=True)
    harness = Harness(client, monkeypatch)
    harness.use_payload(_payload([], [], START))
    response = client.post("/connections", json={"setup_token": SETUP_TOKEN})
    assert response.status_code == 201, response.text
    connection_id = response.json()["id"]
    harness.sync(connection_id)
    for external_id, path, kind in (("chk", CHECKING, "checking"), ("loan", LOAN, "loan")):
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
        payee=PAYEE,
        counterparty_account=LOAN,
        amount="-482.04",
        autopost_policy="wait_for_match",
    )
    return harness, connection_id, _june_instance(schedule_id)


def _spending(client: TestClient) -> dict[str, str]:
    response = client.get("/charts/spending", params={"start": "2026-06-01", "end": "2026-06-30"})
    assert response.status_code == 200, response.text
    return dict(response.json()["tiles"])


def _accept_cards(client: TestClient) -> None:
    for card in _match_cards(client):
        _decide(client, card["id"], "accept")


@pytest.mark.parametrize("accept", ["after_paying", "every_sync"])
@pytest.mark.parametrize("policy", ["auto_post", "wait_for_match"])
@pytest.mark.parametrize("order", ["paying_first", "lender_first"])
@pytest.mark.parametrize("lender", ["split", "one_row", "balance_only"])
@pytest.mark.parametrize("paid", ["482.04", "482.55"])
@pytest.mark.usefixtures("_after_loan_payment")
def test_the_paying_row_is_the_transfer_whatever_the_lender_sends(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    accept: str,
    policy: str,
    order: str,
    lender: str,
    paid: str,
) -> None:
    """The paying row becomes the transfer to the loan (accepting its card
    when its amount differs); the loan equals the lender's figure after each
    sync; nothing is left uncategorized and the payment counts once. A
    lender's one row of the paid amount joins the transfer (the clean pair).
    A lender's row is never a card of the occurrence on its own, so a person
    who accepts every card after every sync gets the same end (decision
    406)."""
    harness, connection_id, _ = _setup(client, monkeypatch, policy)
    harness.use_payload(_payload([], [], START))
    harness.sync(connection_id)
    reported = START + (Decimal(paid) if lender == "one_row" else Decimal("431.85"))
    rows = _lender(lender, paid)
    if order == "lender_first":
        harness.use_payload(_payload([], rows, reported))
        harness.sync(connection_id)
        _run(client)
        assert _balance(client, LOAN) == reported
        if accept == "every_sync":
            assert _match_cards(client) == []
            _accept_cards(client)
    harness.use_payload(_payload([_checking_row(paid)], rows, reported))
    harness.sync(connection_id)
    _run(client)
    _accept_cards(client)
    harness.sync(connection_id)
    _run(client)

    assert _rows(client, CHECKING) == [(f"-{Decimal(paid):.4f}", "posted", LOAN)]
    assert _balance(client, LOAN) == reported
    loan = _rows(client, LOAN)
    assert sum(1 for r in loan if r[2] == CHECKING) == 1  # the payment, once
    if lender == "one_row":  # the lender's own row joined the transfer
        assert not [r for r in loan if r[2] == "expenses.reconciliation_adjustments"]
    assert not [r for r in loan + _rows(client, CHECKING) if "uncategorized" in str(r[2])]
    tiles = _spending(client)
    assert Decimal(tiles["income"]) == 0 and Decimal(tiles["spending"]) == 0, tiles
    assert client.get("/suggestions").json() == []


def _account_id(client: TestClient, path: str) -> str:
    return str(next(a["id"] for a in client.get("/accounts").json() if a["path"] == path))


@pytest.mark.parametrize("how", ["transfer", "split"])
def test_a_loan_s_side_is_never_listed_as_waiting(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    how: str,
) -> None:
    """Neither an entered transfer's loan side nor a ``[Loan]`` split line
    waits for the lender (decision 406, amending 306): the loan's Unmatched
    view is empty, and its comparison with the lender explains nothing that
    is not there (#1456)."""
    # The bank snapshot uses the real fetch timestamp. Return to the
    # test's original day after creating the June occurrence.
    fetched = pinned_clock()
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))
    harness, connection_id, expected_id = _entered_loan_payment(client, monkeypatch, loan_fed=True)
    pinned_clock.set(fetched)
    if how == "split":
        response = client.post(
            f"/transactions/{expected_id}/void",
            json={"note": "Example payment entered as a split"},
        )
        assert response.status_code == 200, response.text
        response = client.post(
            "/categories",
            json={"name": "Interest", "type": "category_expense", "path": "expenses.interest"},
        )
        assert response.status_code == 201, response.text
        response = client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": "expenses.interest",
                "amount": "-482.04",
                "date": "2026-06-20",
                "status": "pending",
            },
        )
        assert response.status_code == 201, response.text
        response = client.put(
            f"/transactions/{response.json()['id']}/split",
            json={
                "lines": [
                    {"category": f"[{LOAN}]", "amount": "-431.85"},
                    {"category": "expenses.interest", "amount": "-50.19"},
                ]
            },
        )
        assert response.status_code == 200, response.text
    harness.use_payload(_payload([], _lender("split", "482.04"), START + Decimal("431.85")))
    harness.sync(connection_id)
    _run(client)
    unmatched = client.get("/transactions", params={"account": LOAN, "status": "unmatched"})
    assert unmatched.status_code == 200, unmatched.text
    assert unmatched.json()["items"] == []
    snapshot = client.get(f"/accounts/{_account_id(client, LOAN)}").json()["bank_snapshot"]
    comparison = snapshot["comparison"]
    assert Decimal(comparison["difference"]) == 0, comparison
    assert Decimal(comparison["unexplained_difference"]) == 0, comparison
    assert comparison["uncleared_count"] == 0, comparison


def test_a_transfer_to_a_fed_property_never_waits_either(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch, migrated_engine: Engine
) -> None:
    """Property follows its feed's balance as a loan does (decision 406)."""
    harness = Harness(client, monkeypatch)
    house = "assets.example_house"

    def payload(checking: list[dict[str, Any]]) -> dict[str, Any]:
        out = _payload(checking, [], Decimal("410000.00"))
        out["accounts"][1] |= {"id": "house", "name": "Example House"}
        return out

    harness.use_payload(payload([]))
    connection_id = client.post("/connections", json={"setup_token": SETUP_TOKEN}).json()["id"]
    harness.sync(connection_id)
    for external_id, path, kind in (("chk", CHECKING, "checking"), ("house", house, "property")):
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
        payee=PAYEE,
        counterparty_account=house,
        amount="-482.04",
        autopost_policy="wait_for_match",
    )
    _june_instance(schedule_id)
    harness.use_payload(payload([_checking_row("482.55")]))
    harness.sync(connection_id)
    _run(client)
    _accept_cards(client)
    assert _rows(client, CHECKING) == [("-482.5500", "posted", house)]


@pytest.mark.usefixtures("_after_loan_payment")
def test_undo_of_an_accepted_card_reopens_the_occurrence(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch, migrated_engine: Engine
) -> None:
    """Accepting turns the paying row into the transfer at once, as for an
    account with no feed (#1299), and Undo gives the row back."""
    harness, connection_id, expected_id = _entered_loan_payment(client, monkeypatch, loan_fed=True)
    harness.use_payload(_payload([_checking_row("482.55")], [], START))
    harness.sync(connection_id)
    _run(client)
    (card,) = _match_cards(client)
    _decide(client, card["id"], "accept")
    assert _rows(client, CHECKING) == [("-482.5500", "posted", LOAN)]
    assert _status(migrated_engine, expected_id) == "void"
    response = client.post(f"/suggestions/{card['id']}/undo")
    assert response.status_code == 200, response.text
    assert sorted(_rows(client, CHECKING)) == [
        ("-482.0400", "pending", LOAN),
        ("-482.5500", "posted", "expenses.uncategorized"),
    ]
    assert ("482.0400", "pending", CHECKING) in _rows(client, LOAN)


@pytest.mark.parametrize("order", ["checking_first", "lender_first", "together"])
@pytest.mark.usefixtures("_after_loan_payment")
def test_under_recommend_accepting_the_cards_counts_the_payment_once(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    order: str,
) -> None:
    """Under Recommend nothing settles on its own: the paying row is the
    transfer's card (the loan sends no row of its own, decision 406) and a
    lender row of exactly the amount is a card to join it. Accepting what
    is offered, in whatever order the rows came, counts the payment once."""
    harness, connection_id, _ = _entered_loan_payment(
        client, monkeypatch, loan_fed=True, auto_match="recommend"
    )
    reported = START + Decimal("482.04")
    lender = _lender("one_row", "482.04")
    steps = {
        "checking_first": [([_checking_row("482.04")], []), ([_checking_row("482.04")], lender)],
        "lender_first": [([], lender), ([_checking_row("482.04")], lender)],
        "together": [([_checking_row("482.04")], lender)],
    }[order]
    harness.use_payload(_payload([], [], START))
    harness.sync(connection_id)
    for checking, loan in steps:
        harness.use_payload(_payload(checking, loan, reported))
        harness.sync(connection_id)
        _run(client)
        for _ in range(3):
            cards = client.get("/suggestions").json()
            if not cards:
                break
            for card in cards:
                response = client.post(
                    f"/suggestions/{card['id']}/decide", json={"decision": "accept"}
                )
                assert response.status_code == 200, response.text
            _run(client)
    harness.sync(connection_id)
    _run(client)

    assert client.get("/suggestions").json() == []
    assert _rows(client, CHECKING) == [("-482.0400", "posted", LOAN)]
    assert [r for r in _rows(client, LOAN) if r[2] != "equity.revaluation"] == [
        ("482.0400", "posted", CHECKING)
    ]
    assert _balance(client, LOAN) == reported
