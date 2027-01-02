"""What a match card says did not agree (#1837, decision 491).

The card names each of the schedule's criteria the bank row does not meet,
whatever reason the proposal stores. Synthetic data only; dates from the
pinned clock (#533); money is Decimal (guardrail 1).
"""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from purser.core.matching import BankText
from purser.models import Transaction
from tests.conftest import today
from tests.test_match_decision import _bill, _card, _reasons
from tests.test_matching_concurrency import BILLS, CHECKING, Bills
from tests.test_two_bills_one_row import _bank, _commit_pass, _session

PAY = "4600.00"
SAVINGS = "assets.savings"
WITHIN = {"mode": "within", "within_amount": Decimal("150.00"), "match_days": 3}


def _draft(client: TestClient, bill: uuid.UUID) -> dict[str, Any]:
    cards = client.get("/suggestions", params={"kind": "match"}).json()
    (draft,) = [c["draft"] for c in cards if c["draft"]["expected_id"] == str(bill)]
    return dict(draft)


@pytest.fixture
def ledger(admin_client: TestClient) -> TestClient:
    Bills()
    return admin_client


@pytest.mark.parametrize(
    ("amount", "days", "reason", "failed"),
    [
        # The two cases of the issue: 6.40 less and 4 days early fails the
        # date alone; 240.00 more and 2 days late fails the amount alone.
        ("4593.60", -4, "difference", ["date"]),
        ("4840.00", 2, "price_changed", ["amount"]),
        ("4840.00", -4, "price_changed", ["amount", "date"]),
    ],
)
def test_the_card_names_the_criteria_that_failed(
    ledger: TestClient, amount: str, days: int, reason: str, failed: list[str]
) -> None:
    bill = _bill(PAY, "Example Payroll", 0, **WITHIN)
    row = _bank(amount, "Example Payroll", days)
    _commit_pass([bill])
    assert _reasons() == {(bill, row): reason}
    draft = _draft(ledger, bill)
    assert draft["failed"] == failed
    # Money in has no price: "Price changed" is a bill's wording.
    assert draft["price_changed"] is False


def test_varying_timing_has_its_own_days(ledger: TestClient) -> None:
    # Four days early is outside the three days, and inside the window of a
    # schedule whose timing varies (decision 486).
    bill = _bill(PAY, "Example Payroll", 0, rrule="FREQ=MONTHLY", **WITHIN, timing_varies=True)
    _bank("4840.00", "Example Payroll", -4)
    _commit_pass([bill])
    assert _draft(ledger, bill)["failed"] == ["amount"]


def test_the_bank_text_is_a_criterion(ledger: TestClient) -> None:
    bill = _bill("-40.00", "Example Water")
    _bank("-40.00", "CHECK 1042", 2)
    _commit_pass([bill])
    draft = _draft(ledger, bill)
    assert (draft["reason"], draft["failed"]) == ("payee", ["bank_text"])


def test_a_fixed_bill_at_another_amount_changed_its_price(ledger: TestClient) -> None:
    bill = _bill("-40.00", "Example Water")
    _bank("-41.10", "Example Water", 5)
    _commit_pass([bill])
    draft = _draft(ledger, bill)
    assert draft["failed"] == ["amount", "date"] and draft["price_changed"] is True


def test_an_amount_within_the_limit_did_not_change_the_price(ledger: TestClient) -> None:
    bill = _bill("-40.00", "Example Water", **{**WITHIN, "within_amount": Decimal("5.00")})
    _bank("-41.10", "Example Water", 5)
    _commit_pass([bill])
    draft = _draft(ledger, bill)
    assert draft["failed"] == ["date"] and draft["price_changed"] is False


def test_an_estimated_bill_has_no_price_to_change(ledger: TestClient) -> None:
    bill = _bill("-40.00", "Example Water")
    with _session() as session:
        session.execute(text("UPDATE schedules SET amount_type = 'estimated'"))
        session.commit()
    _bank("-41.10", "Example Water")
    _commit_pass([bill])
    draft = _draft(ledger, bill)
    assert draft["failed"] == ["amount"] and draft["price_changed"] is False


def test_an_old_estimate_proposal_shows_what_failed(ledger: TestClient) -> None:
    """The card is read afresh, so a proposal that stores the retired
    ``estimate`` reason, filed before the field, needs nothing rewritten."""
    bill = _bill(PAY, "Example Payroll", 0, **WITHIN)
    row = _bank("4593.60", "Example Payroll", -4)
    _card(bill, row, "estimate")
    draft = _draft(ledger, bill)
    assert (draft["reason"], draft["failed"]) == ("estimate", ["date"])


def test_a_card_that_waits_for_a_person_only_has_nothing_failed(ledger: TestClient) -> None:
    bill = _bill(PAY, "Example Payroll", 0, **WITHIN)
    row = _bank("4593.60", "Example Payroll", 1)
    _card(bill, row, "recommend")
    draft = _draft(ledger, bill)
    assert (draft["reason"], draft["failed"]) == ("recommend", [])


def test_an_entry_no_schedule_made_wants_its_amount_and_date(ledger: TestClient) -> None:
    resp = ledger.post(
        "/transactions",
        json={
            "account": CHECKING,
            "category": BILLS,
            "amount": "-25.00",
            "date": today().isoformat(),
            "payee": "Example Shop",
            "status": "expected",
        },
    )
    assert resp.status_code == 201, resp.text
    entry = uuid.UUID(resp.json()["id"])
    row = _bank("-26.00", "Example Shop", 1)
    _card(entry, row, "returned")
    assert _draft(ledger, entry)["failed"] == ["amount"]


def test_a_linked_transfer_is_judged_by_the_texts_the_bank_sent(ledger: TestClient) -> None:
    """A schedule with its own bank text reads the linked rows' texts, as the
    matcher does, not the link's generated label."""
    resp = ledger.post("/accounts", json={"name": "Savings", "type": "savings", "path": SAVINGS})
    assert resp.status_code == 201, resp.text
    bill = _bill(
        "-75.00",
        None,
        1,
        counterparty_account_ref=SAVINGS,
        payee_match="contains",
        payee_match_texts=[BankText("example transfer")],
    )
    out = _bank("-75.00", "EXAMPLE TRANSFER OUT", 5)
    into = _bank("75.00", "EXAMPLE DEPOSIT", 5, account=SAVINGS)
    resp = ledger.post(
        "/matching/confirm-transfer", json={"outgoing_id": str(out), "incoming_id": str(into)}
    )
    assert resp.status_code == 200, resp.text
    with _session() as session:
        linked = session.scalars(select(Transaction.id).where(Transaction.status == "posted")).one()
    _card(bill, linked, "returned")
    assert _draft(ledger, bill)["failed"] == ["date"]
