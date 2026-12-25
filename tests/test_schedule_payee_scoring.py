"""A schedule's payee is what its occurrences that carry none look for (#1473,
decision 405).

A transfer schedule's instances store no payee, so matching compared the
bank's text with the instance's description, the schedule's memo. A
schedule whose payee is the bank's own text and whose memo describes the
payment then scored the paying bank row poorly, and a lender's row on the
other account whose text resembles the memo took the occurrence. Synthetic
data; dates in June 2026 as in ``tests/test_schedule_transfer_signal``.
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
from tests.test_transfer_occurrence_variation import CHECKING, LOAN, _payload
from tests.test_transfers import SETUP_TOKEN, Harness, _epoch

BANK_TEXT = "EXLOANPAY"
PAYING = {"id": "chk-out", "posted": _epoch(20), "amount": "-482.55", "description": BANK_TEXT}
PRINCIPAL = {
    "id": "loan-principal",
    "posted": _epoch(20),
    "amount": "431.85",
    "description": "LOAN PAYMENT PRINCIPAL",
}
INTEREST = {
    "id": "loan-interest",
    "posted": _epoch(20),
    "amount": "50.70",
    "description": "LOAN PAYMENT INTEREST",
}


def _entered(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> tuple[Harness, str, str]:
    """Both accounts fed; the schedule's payee is the bank's text and its
    memo describes the payment; June's occurrence entered (pending)."""
    harness = Harness(client, monkeypatch)
    harness.use_payload(_payload([], []))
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
        payee=BANK_TEXT,
        memo="Car loan payment",
        counterparty_account=LOAN,
        amount="-482.04",
        autopost_policy="auto_post",
    )
    expected_id = _june_instance(schedule_id)
    due_entries.run_job()
    return harness, connection_id, expected_id


def _proposal(engine: Engine, expected_id: str) -> tuple[str, str | None, Decimal] | None:
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT m.state, m.review_reason, p.amount FROM matches m"
                " JOIN postings p ON p.transaction_id = m.posted_id"
                " JOIN accounts a ON a.id = p.account_id AND NOT a.is_virtual"
                " WHERE m.expected_id = :e AND m.state = 'proposed'"
            ),
            {"e": expected_id},
        ).one_or_none()
    return None if row is None else (row[0], row[1], Decimal(row[2]))


def _scheduled(engine: Engine, expected_id: str) -> Decimal:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT p.amount FROM postings p JOIN accounts a ON a.id = p.account_id"
                " WHERE p.transaction_id = :e AND a.path::text = :path"
            ),
            {"e": expected_id, "path": CHECKING},
        ).scalar_one()


def _unmatched(client: TestClient, expected_id: str) -> dict[str, Any]:
    response = client.get("/matching/unmatched", params={"direction": "expected"})
    assert response.status_code == 200, response.text
    return next(r for r in response.json() if r["transaction_id"] == expected_id)


@pytest.mark.parametrize("lender_rows", [False, True])
def test_the_paying_row_gets_the_card_not_the_lender_s(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    lender_rows: bool,
) -> None:
    harness, connection_id, expected_id = _entered(client, monkeypatch)
    # Past the held row's wait (the transfer window), so the card shows.
    pinned_clock.set(datetime(2026, 6, 27, 15, tzinfo=UTC))
    harness.use_payload(_payload([PAYING], [PRINCIPAL, INTEREST] if lender_rows else []))
    harness.sync(connection_id)
    assert client.post("/matching/run").status_code == 200

    assert _proposal(migrated_engine, expected_id) == (
        "proposed",
        "price_changed",
        Decimal("-482.55"),
    )
    (card,) = client.get("/suggestions", params={"kind": "match"}).json()
    assert card["draft"]["reason"] == "price_changed"
    assert Decimal(card["draft"]["posted_amount"]) == Decimal("-482.55")
    report = _unmatched(client, expected_id)
    assert report["has_proposed_match"] is True
    assert report["proposed_posted_id"] == card["draft"]["posted_id"]


def test_an_earlier_proposal_on_the_lender_s_row_is_replaced(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    """A machine proposal an earlier pass left on the lender's row gives way
    to the clearly better paying row at the next pass (decision 213)."""
    harness, connection_id, expected_id = _entered(client, monkeypatch)
    pinned_clock.set(datetime(2026, 6, 27, 15, tzinfo=UTC))
    harness.use_payload(_payload([PAYING], [PRINCIPAL, INTEREST]))
    harness.sync(connection_id)
    with migrated_engine.begin() as conn:
        conn.execute(text("DELETE FROM suggestions WHERE kind = 'match'"))
        conn.execute(text("DELETE FROM matches WHERE expected_id = :e"), {"e": expected_id})
        principal = conn.execute(
            text(
                "SELECT t.id FROM transactions t JOIN postings p ON p.transaction_id = t.id"
                " WHERE p.amount = 431.85 AND t.superseded_by IS NULL"
            )
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO matches (expected_id, posted_id, score, variance, state,"
                " review_reason, restore_expected_status)"
                " VALUES (:e, :p, 0.83, -50.19, 'proposed', 'ambiguous', 'pending')"
            ),
            {"e": expected_id, "p": principal},
        )
    assert client.post("/matching/run").status_code == 200

    assert _proposal(migrated_engine, expected_id) == (
        "proposed",
        "price_changed",
        Decimal("-482.55"),
    )


def test_the_lender_s_split_rows_alone_raise_no_card(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    """The lender reports the payment as principal and interest before the
    paying row comes: with a feed on both accounts its rows are no
    candidates on their own, so no card asks to settle the payment with the
    principal alone; the paying row, when it comes, is the card."""
    harness, connection_id, expected_id = _entered(client, monkeypatch)
    pinned_clock.set(datetime(2026, 6, 27, 15, tzinfo=UTC))
    harness.use_payload(_payload([], [PRINCIPAL, INTEREST]))
    harness.sync(connection_id)
    assert client.post("/matching/run").status_code == 200
    assert _proposal(migrated_engine, expected_id) is None
    assert client.get("/suggestions", params={"kind": "match"}).json() == []

    harness.use_payload(_payload([PAYING], [PRINCIPAL, INTEREST]))
    harness.sync(connection_id)
    assert client.post("/matching/run").status_code == 200
    assert _proposal(migrated_engine, expected_id) == (
        "proposed",
        "price_changed",
        Decimal("-482.55"),
    )


@pytest.mark.parametrize("payee", ["Payment", "Loan"])
def test_a_one_word_transfer_payee_in_the_lender_s_text(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    payee: str,
) -> None:
    """Decision 397's containment reaches a transfer schedule's payee
    (decision 405): "Payment" or "Loan" is in the lender's "LOAN PAYMENT
    PRINCIPAL". Those rows are no candidates beside a fed paying account. A
    paying row with neither that word nor the scheduled amount is not
    suggested; one of the scheduled amount is, as a question."""
    import tests.test_schedule_payee_scoring as here

    monkeypatch.setattr(here, "BANK_TEXT", payee)
    harness, connection_id, expected_id = _entered(client, monkeypatch)
    pinned_clock.set(datetime(2026, 6, 27, 15, tzinfo=UTC))
    paying = {**PAYING, "description": "ONLINE PMT 0042"}
    harness.use_payload(_payload([paying], [PRINCIPAL, INTEREST]))
    harness.sync(connection_id)
    assert client.post("/matching/run").status_code == 200

    assert _proposal(migrated_engine, expected_id) is None

    scheduled = _scheduled(migrated_engine, expected_id)
    exact = {**paying, "id": "chk-exact", "amount": str(scheduled)}
    harness.use_payload(_payload([paying, exact], [PRINCIPAL, INTEREST]))
    harness.sync(connection_id)
    assert client.post("/matching/run").status_code == 200
    assert _proposal(migrated_engine, expected_id) == ("proposed", "payee", scheduled)
    (card,) = client.get("/suggestions", params={"kind": "match"}).json()
    # The question is asked by the schedule's payee, not the account name.
    assert card["headline"].startswith(f"Is this {payee}? {scheduled:.2f}")
