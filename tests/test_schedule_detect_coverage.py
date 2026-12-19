"""Schedule detection skips a pattern a schedule's occurrences settle
(#1458, decision 400).

A loan payment scheduled as split lines (a ``[Loan]`` principal line,
interest and escrow) has no counterparty, so the (account, counterparty)
check never saw it: once its occurrences settled the monthly bank rows, each
row carried a ``[Loan]`` leg and detection proposed a second, transfer-shaped
schedule for the same payment. A paycheck with a ``[Savings]`` line had the same
gap, read from the savings side. Synthetic accounts
and amounts; dates come from the pinned clock (#533); money is Decimal
(guardrail 1).
"""

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser import schedules
from purser.core.budgets import add_months
from purser.schedules import materialize_all_job
from tests.conftest import PinnedClock, today
from tests.test_loans import CASH, DEBT, ESCROW, INTEREST, _account
from tests.test_schedule_lines import UNCATEGORIZED, _feed, _match

LENDER = "Example Loan Servicing"
STREAMING = "Example Streaming"
SALARY = "income.example_salary"
TAXES = "expenses.example_taxes"
SAVINGS = "assets.example_savings"


def _seed(client: TestClient) -> None:
    _account(client, "checking", CASH)
    _account(client, "loan", DEBT)
    _account(client, "category_expense", INTEREST)
    _account(client, "category_expense", ESCROW)
    _account(client, "category_expense", UNCATEGORIZED)
    _account(client, "category_income", SALARY)
    _account(client, "category_expense", TAXES)
    _account(client, "savings", SAVINGS)


def _schedule(client: TestClient, **fields: Any) -> str:
    response = client.post(
        "/schedules",
        json={
            "account": CASH,
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "autopost_policy": "wait_for_match",
            **fields,
        },
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def _loan_schedule(client: TestClient) -> str:
    return _schedule(
        client,
        category=ESCROW,
        payee=LENDER,
        lines=[
            {"category": f"[{DEBT}]", "amount": "-1200.00"},
            {"category": INTEREST, "amount": "-300.00"},
            {"category": ESCROW, "amount": "-225.00"},
        ],
    )


def _paycheck_schedule(client: TestClient) -> str:
    return _schedule(
        client,
        category=SALARY,
        payee="Example Employer",
        lines=[
            {"category": SALARY, "amount": "4000.00"},
            {"category": TAXES, "amount": "-900.00"},
            {"category": f"[{SAVINGS}]", "amount": "-600.00"},
        ],
    )


def _slot(client: TestClient, rule: str) -> str:
    materialize_all_job()  # the nightly job lays the next occurrences
    slots = client.get(f"/schedules/{rule}").json()["instances"]
    (slot,) = [item for item in slots if item["date"] == today().isoformat()]
    return str(slot["transaction_id"])


def _three_months(
    client: TestClient, pinned_clock: PinnedClock, rule: str, amount: str, payee: str
) -> None:
    """Three monthly bank rows of ``amount``, each settled by the schedule's
    occurrence (the bank row takes the schedule's lines), next to an
    unrelated monthly bill on the same account that no schedule covers,
    from the pinned day on."""
    start = today()
    for month in range(3):
        day = add_months(start, month).replace(day=10)
        pinned_clock.set(datetime(day.year, day.month, day.day, 12, tzinfo=UTC))
        _match(client, _slot(client, rule), _feed(amount, account=CASH, payee=payee))
        _feed("-15.99", account=CASH, payee=STREAMING)


def _start(client: TestClient, pinned_clock: PinnedClock) -> None:
    start = add_months(today(), -2).replace(day=10)
    pinned_clock.set(datetime(start.year, start.month, start.day, 12, tzinfo=UTC))
    _seed(client)


def _schedule_cards(client: TestClient) -> list[dict[str, Any]]:
    resp = client.post("/schedules/detect")
    assert resp.status_code == 200, resp.text
    resp = client.get("/suggestions", params={"kind": "schedule", "status": "all"})
    assert resp.status_code == 200, resp.text
    return list(resp.json())


def _open_drafts(client: TestClient) -> list[dict[str, Any]]:
    return [card["draft"] for card in _schedule_cards(client) if card["status"] == "open"]


def test_a_split_line_loan_schedule_covers_the_rows_it_settles(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    client = admin_client
    _start(client, pinned_clock)
    rule = _loan_schedule(client)
    _three_months(client, pinned_clock, rule, "-1725.00", "LOAN SVC")

    drafts = _open_drafts(client)
    # No second schedule for the loan payment the split-line schedule pays.
    assert not [d for d in drafts if d.get("counterparty_account") == DEBT], drafts
    # The unrelated pattern on the same account is still recommended.
    assert [d["payee"] for d in drafts] == [STREAMING], drafts


def test_a_paycheck_schedule_covers_the_rows_its_savings_line_moves(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    """A paycheck with a ``[Savings]`` line: the settled row has two real
    legs, so detection reads it from the savings side, an account the
    schedule is not on, and proposed a 600.00 transfer from checking."""
    client = admin_client
    _start(client, pinned_clock)
    rule = _paycheck_schedule(client)
    _three_months(client, pinned_clock, rule, "2500.00", "EXAMPLE EMPLOYER DIR DEP")

    assert [d["payee"] for d in _open_drafts(client)] == [STREAMING]


def test_an_open_duplicate_card_is_withdrawn_on_the_next_scan(
    admin_client: TestClient, pinned_clock: PinnedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A duplicate card an earlier version opened goes at the next scan."""
    client = admin_client
    _start(client, pinned_clock)
    rule = _loan_schedule(client)
    _three_months(client, pinned_clock, rule, "-1725.00", "LOAN SVC")
    with monkeypatch.context() as patched:
        patched.setattr(schedules, "_settled_by_schedules", lambda session, since: set())
        (duplicate,) = [d for d in _open_drafts(client) if d.get("counterparty_account") == DEBT]

    cards = _schedule_cards(client)
    (gone,) = [c for c in cards if c["draft"].get("counterparty_account") == DEBT]
    assert gone["status"] == "withdrawn"
    assert duplicate["account"] == CASH
