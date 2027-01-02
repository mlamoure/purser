"""A manual transfer between two accounts whose banks both report it is
counted once when the bank transactions post (#1803, DESIGN §5.12).

A person enters a transfer; each bank then sends its own transaction. Each
bank transaction fits the transfer's side on its account and, as a pair, the
other bank transaction. Those two fits are the same transfer, so they are no
second candidate: under "when certain" each joins its side, as they do for a
transfer a schedule entered. Anything the exact amount, the accounts and the
dates leave open is still a card. Through the REST API and a synthetic feed.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import PinnedClock
from tests.test_recommend_fed_transfer import _payload
from tests.test_transfers import SETUP_TOKEN, Harness, _epoch

CHECKING = "assets.checking"
CARD = "liabilities.example_card"
ONCE = (Decimal("-100.00"), Decimal("100.00"))
TWICE = (Decimal("-200.00"), Decimal("200.00"))


def _row(row_id: str, amount: str, day: int = 20, *, pending: bool = False) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": row_id,
        "posted": _epoch(day),
        "amount": amount,
        "description": f"EXAMPLE BANK {row_id.upper()}",
    }
    return {**row, "pending": True} if pending else row


OUT = _row("chk-out", "-100.00")
IN = _row("card-in", "100.00")


class Household:
    """Checking and a card, each with its own feed, and what a person does."""

    def __init__(self, client: TestClient, monkeypatch: pytest.MonkeyPatch, auto_match: str):
        self.client = client
        self.harness = Harness(client, monkeypatch)
        self._ok(client.put("/config", json={"auto_match": auto_match}))
        self.harness.use_payload(_payload([], []))
        connected = self._ok(client.post("/connections", json={"setup_token": SETUP_TOKEN}))
        self.connection = connected["id"]
        self.harness.sync(self.connection)
        for external_id, path, kind in (
            ("chk", CHECKING, "checking"),
            ("loan", CARD, "credit_card"),
        ):
            self._ok(
                client.post(
                    f"/connections/{self.connection}/map",
                    json={
                        "external_id": external_id,
                        "create": {"name": external_id, "type": kind, "path": path},
                    },
                )
            )

        accounts = self._ok(client.get("/accounts"))
        self.account_ids = {account["path"]: account["id"] for account in accounts}

    @staticmethod
    def _ok(response: Any) -> Any:
        assert response.status_code < 300, response.text
        return response.json()

    def enter(self, day: int = 20, **body: Any) -> str:
        """The transfer as a person enters it; recorded as pending by default."""
        entered = self._ok(
            self.client.post(
                "/transactions/transfer",
                json={
                    "from_account": CHECKING,
                    "to_account": CARD,
                    "amount": "100.00",
                    "date": f"2026-06-{day}",
                    "memo": "card payment",
                    **body,
                },
            )
        )
        return str(entered["id"])

    def sync(self, checking: list[dict[str, Any]], card: list[dict[str, Any]]) -> None:
        self.harness.use_payload(_payload(checking, card))
        self.harness.sync(self.connection)
        self._ok(self.client.post("/matching/run"))

    def balances(self) -> tuple[Decimal, Decimal]:
        checking, card = (
            Decimal(
                self._ok(self.client.get(f"/accounts/{self.account_ids[path]}/balance"))["balance"]
            )
            for path in (CHECKING, CARD)
        )
        return checking, card

    def cards(self) -> list[dict[str, Any]]:
        return [
            c for c in self._ok(self.client.get("/suggestions")) if c["kind"] == "transfer_pair"
        ]

    def rows(self, account: str) -> list[dict[str, Any]]:
        return list(
            self._ok(self.client.get("/transactions", params={"account": account}))["items"]
        )


@pytest.fixture
def certain(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    pinned_clock: PinnedClock,
) -> Household:
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))
    return Household(client, monkeypatch, "when_certain")


@pytest.mark.parametrize("status", ["pending", "posted"])
@pytest.mark.parametrize("seen_pending", [True, False])
def test_both_bank_transactions_post_and_the_transfer_counts_once(
    certain: Household, seen_pending: bool, status: str
) -> None:
    transfer = certain.enter(status=status)
    assert certain.balances() == ONCE
    if seen_pending:
        certain.sync(
            [_row("chk-out", "-100.00", pending=True)], [_row("card-in", "100.00", pending=True)]
        )
    certain.sync([OUT], [IN])

    assert certain.balances() == ONCE
    assert certain.cards() == []
    # The person's own transfer is the one left, on both accounts, with its
    # memo and both banks' transactions behind it.
    for account in (CHECKING, CARD):
        (row,) = certain.rows(account)
        assert (row["id"], row["status"], row["memo"]) == (transfer, "posted", "card payment")
        assert {s["cleared_by"] for s in row["transfer_clearing"]["sides"]} == {"bank"}
        assert row["transfer_clearing"]["label"] is None
    # The next sync changes nothing.
    certain.sync([OUT], [IN])
    assert certain.balances() == ONCE


def _decide(household: Household, card: dict[str, Any], decision: str) -> None:
    household._ok(
        household.client.post(f"/suggestions/{card['id']}/decide", json={"decision": decision})
    )


def _pairs(household: Household) -> set[frozenset[str]]:
    return {
        frozenset((c["draft"]["outgoing_id"], c["draft"]["incoming_id"])) for c in household.cards()
    }


def test_one_bank_transaction_posts_while_the_other_is_still_pending(certain: Household) -> None:
    """The posted one joins at once; the other when it posts."""
    certain.enter()
    certain.sync([OUT], [_row("card-in", "100.00", pending=True)])
    assert certain.balances() == (Decimal("-100.00"), Decimal("200.00"))
    certain.sync([OUT], [IN])
    assert certain.balances() == ONCE
    assert certain.cards() == []


def test_two_equal_transfers_and_one_bank_pair_are_asked_about(certain: Household) -> None:
    """The bank pair fits either transfer: Purser asks and does not pick."""
    certain.enter()
    certain.enter(day=21)
    certain.sync([OUT], [IN])
    assert {row["status"] for row in certain.rows(CHECKING)} == {"pending", "posted"}
    assert len(certain.rows(CHECKING)) == 3
    assert certain.cards()


def test_two_bank_pairs_and_one_transfer_are_asked_about(certain: Household) -> None:
    """Either bank transaction on each account fits the transfer's side."""
    certain.enter()
    certain.sync(
        [OUT, _row("chk-out-2", "-100.00", day=21)], [IN, _row("card-in-2", "100.00", day=21)]
    )
    assert len(certain.rows(CHECKING)) == len(certain.rows(CARD)) == 3
    assert certain.cards()


def test_a_bank_pair_outside_the_transfer_window_is_asked_about(certain: Household) -> None:
    """One bank transaction 6 days from the transfer's date: that account's
    side is a card, so nothing else about the pair is decided either."""
    certain.enter(day=14)
    certain.sync([OUT], [_row("card-in", "100.00", day=17)])
    assert certain.balances() == TWICE
    assert certain.cards()


def test_unlinking_gives_both_bank_transactions_back_for_good(certain: Household) -> None:
    transfer = certain.enter()
    certain.sync([OUT], [IN])
    assert certain.balances() == ONCE
    certain._ok(certain.client.post(f"/transactions/{transfer}/unlink-transfer"))
    certain.sync([OUT], [IN])
    assert len(certain.rows(CHECKING)) == len(certain.rows(CARD)) == 2
    assert certain.balances() == TWICE


def test_a_side_the_person_unlinked_is_asked_about_when_the_other_bank_reports(
    certain: Household,
) -> None:
    """Unlinked, checking's bank transaction is not this transfer's: the
    card's then fits both the transfer and that one."""
    transfer = certain.enter()
    certain.sync([OUT], [])
    assert certain.balances() == ONCE
    certain._ok(certain.client.post(f"/transactions/{transfer}/unlink-transfer"))
    certain.sync([OUT], [IN])
    assert certain.balances() == TWICE
    assert len(certain.cards()) == 2


@pytest.fixture
def recommend(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    pinned_clock: PinnedClock,
) -> Household:
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))
    return Household(client, monkeypatch, "recommend")


def test_recommend_first_joins_nothing_until_the_person_accepts(recommend: Household) -> None:
    transfer = recommend.enter()
    recommend.sync([OUT], [IN])
    assert recommend.balances() == TWICE
    for _ in range(2):
        # One side at a time: the other bank transaction's card follows.
        join = next(
            c
            for c in recommend.cards()
            if transfer in (c["draft"]["outgoing_id"], c["draft"]["incoming_id"])
        )
        _decide(recommend, join, "accept")
        recommend.sync([OUT], [IN])
    assert recommend.balances() == ONCE
    assert recommend.cards() == []


def test_a_rejected_side_is_not_settled_around_the_person(recommend: Household) -> None:
    """The person said the card's bank transaction is not this transfer's:
    checking's then fits both the transfer and that one, and stays asked
    about after matching is set to "when certain"."""
    transfer = recommend.enter()
    recommend.sync([OUT], [IN])
    (rejected,) = [c for c in recommend.cards() if c["draft"]["outgoing_id"] == transfer]
    _decide(recommend, rejected, "reject")
    left = _pairs(recommend)
    recommend._ok(recommend.client.put("/config", json={"auto_match": "when_certain"}))
    recommend.sync([OUT], [IN])
    assert recommend.balances() == TWICE
    assert _pairs(recommend) == left
    assert len(left) == 2
