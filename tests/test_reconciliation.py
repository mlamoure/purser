"""Account reconciliation: one entry to the bank's figure (issue #268, DESIGN
§3.7, decisions 61 and 215).

Every seeded date is relative to today (UTC) and in the past, so nothing here
depends on the day of the month (#262).
"""

import os
import threading
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import purser.config
import purser.db
from purser import balances, crypto, ledger, matching, reconciliation, review
from purser.admin import account_delete
from purser.core import ledger as core
from purser.models import (
    Account,
    AccountReconciliation,
    ApiToken,
    AuditLog,
    Event,
    Match,
    Transaction,
    User,
)
from tests.conftest import TEST_ENCRYPTION_KEY, now, today


def _opened() -> date:
    """The day of the opening rows."""
    return today() - timedelta(days=20)


def _statement() -> date:
    """The first statement date."""
    return today() - timedelta(days=10)


def _later() -> date:
    return today() - timedelta(days=5)


# --------------------------------------------------------------------------
# REST fixture
# --------------------------------------------------------------------------


@pytest.fixture
def seeded(admin_client: TestClient) -> dict[str, str]:
    """Admin session; checking holding 100.00 and a card owing 400.00, both
    from posted rows dated OPENED."""
    ids: dict[str, str] = {}
    for key, name, type_, path in [
        ("checking", "Checking", "checking", "assets.checking"),
        ("card", "Card", "credit_card", "liabilities.card"),
        ("loan", "Loan", "loan", "liabilities.loan"),
    ]:
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
        ids[key] = resp.json()["id"]
    resp = admin_client.post(
        "/categories", json={"name": "Seed", "type": "category_expense", "path": "expenses.seed"}
    )
    assert resp.status_code == 201, resp.text
    ids["category"] = resp.json()["id"]
    _post(admin_client, "assets.checking", "100.00", _opened())
    _post(admin_client, "liabilities.card", "-400.00", _opened())
    return ids


def _post(
    client: TestClient, account: str, amount: str, on: date, *, status: str = "posted"
) -> str:
    resp = client.post(
        "/transactions",
        json={
            "account": account,
            "category": "expenses.seed",
            "amount": amount,
            "date": on.isoformat(),
            "payee": "Synthetic Payee",
            "status": status,
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _reconcile(client: TestClient, account_id: str, **body: Any) -> Any:
    payload = {"as_of": _statement().isoformat(), **body}
    return client.post(f"/accounts/{account_id}/reconcile", json=payload)


def _count(engine: Engine, sql: str, **params: Any) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(sql), params).scalar_one())


# --------------------------------------------------------------------------
# REST: one entry to the bank's figure (decision 215)
# --------------------------------------------------------------------------


def _account(client: TestClient, account_id: str) -> dict[str, Any]:
    body: dict[str, Any] = client.get(f"/accounts/{account_id}").json()
    return body


def _balance_on(client: TestClient, account_id: str, on: date) -> Decimal:
    resp = client.get(f"/accounts/{account_id}/balance", params={"as_of": on.isoformat()})
    assert resp.status_code == 200, resp.text
    return Decimal(resp.json()["balance"])


def _records(engine: Engine, account_id: str) -> int:
    return _count(
        engine, "SELECT COUNT(*) FROM account_reconciliations WHERE account_id = :a", a=account_id
    )


def test_reconcile_posts_one_adjustment_and_a_repeat_posts_nothing(
    seeded: dict[str, str], client: TestClient, migrated_engine: Engine
) -> None:
    checking = seeded["checking"]
    first = _reconcile(client, checking, statement_balance="125.00")
    assert first.status_code == 200, first.text
    result = first.json()
    assert "created" not in result and "reconciled_through" not in result
    assert result["dry_run"] is False
    assert result["basis"] == "posted"
    assert Decimal(result["statement_balance"]) == Decimal("125.00")
    assert Decimal(result["target_balance"]) == Decimal("125.00")
    assert Decimal(result["ledger_balance"]) == Decimal("100.00")
    assert Decimal(result["adjustment"]) == Decimal("25.00")
    assert Decimal(result["balance_today"]) == Decimal("125.00")
    assert result["category"] == reconciliation.CATEGORY_PATH
    assert result["last_reconciled_on"] == _statement().isoformat()

    account = _account(client, checking)
    assert account["last_reconciled_on"] == _statement().isoformat()
    assert "reconciliation" not in account and "reconciled_through" not in account
    assert _balance_on(client, checking, _statement()) == Decimal("125.00")

    # The adjustment: one posted, system-origin row in the system category,
    # needing review so a person sees it (decision 141), with the bank's
    # figure in its words.
    detail = client.get(f"/transactions/{result['adjustment_tx_id']}").json()
    assert detail["status"] == "posted"
    assert detail["origin"] == "system"
    assert detail["date"] == _statement().isoformat()
    assert detail["payee"] == reconciliation.PAYEE
    assert detail["description"] == f"Reconciled to 125.00 on {_statement().isoformat()}"
    assert detail["category_path"] == reconciliation.CATEGORY_PATH
    assert sum(Decimal(p["amount"]) for p in detail["postings"]) == 0
    assert detail["needs_review"] is True
    assert detail["review_reason"] == "reconciliation_adjustment"
    flagged = client.get("/transactions", params={"needs_review": "true", "limit": 200}).json()
    assert result["adjustment_tx_id"] in {row["id"] for row in flagged["items"]}

    # An agent's retry after a timeout: the difference that remains is 0, so
    # nothing posts; the call is recorded like any other.
    retry = _reconcile(client, checking, statement_balance="125.00")
    assert retry.status_code == 200, retry.text
    again = retry.json()
    assert Decimal(again["adjustment"]) == 0 and again["adjustment_tx_id"] is None
    assert Decimal(again["ledger_balance"]) == Decimal("125.00")
    assert again["reconciliation_id"] != result["reconciliation_id"]
    assert _records(migrated_engine, checking) == 2
    assert _count(migrated_engine, "SELECT COUNT(*) FROM transactions WHERE origin = 'system'") == 1
    assert (
        _count(migrated_engine, "SELECT COUNT(*) FROM audit_log WHERE action = 'account.reconcile'")
        == 2
    )
    assert (
        _count(migrated_engine, "SELECT COUNT(*) FROM events WHERE type = 'account.reconciled'")
        == 2
    )


def test_a_matching_register_is_recorded_and_moves_the_date(
    seeded: dict[str, str], client: TestClient, migrated_engine: Engine
) -> None:
    """No transaction, and "last reconciled" moves (Mike: set also when the
    register already matches). A matching earlier date leaves it where it is."""
    checking = seeded["checking"]
    transactions_before = _count(migrated_engine, "SELECT COUNT(*) FROM transactions")
    resp = _reconcile(client, checking, as_of=_later().isoformat(), statement_balance="100.00")
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert Decimal(result["adjustment"]) == 0
    assert result["adjustment_tx_id"] is None and result["category"] is None
    assert result["reconciliation_id"] is not None
    assert _count(migrated_engine, "SELECT COUNT(*) FROM transactions") == transactions_before
    with migrated_engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT adjustment, adjustment_tx_id FROM account_reconciliations"
                " WHERE account_id = :a"
            ),
            {"a": checking},
        ).one()
    assert row.adjustment == 0 and row.adjustment_tx_id is None
    assert _account(client, checking)["last_reconciled_on"] == _later().isoformat()

    earlier = _reconcile(client, checking, statement_balance="100.00")
    assert earlier.status_code == 200 and Decimal(earlier.json()["adjustment"]) == 0
    assert earlier.json()["last_reconciled_on"] == _later().isoformat()
    assert _account(client, checking)["last_reconciled_on"] == _later().isoformat()


def test_statements_in_date_order_post_once(seeded: dict[str, str], client: TestClient) -> None:
    """The review's sequence 1: the first statement shows a 10.00 deposit the
    register lacks; a 50.00 deposit lands between the statements; the second
    statement then posts nothing."""
    checking = seeded["checking"]
    first = _reconcile(client, checking, statement_balance="110.00").json()
    assert Decimal(first["adjustment"]) == Decimal("10.00")
    _post(client, "assets.checking", "50.00", _statement() + timedelta(days=2))
    second = _reconcile(client, checking, as_of=_later().isoformat(), statement_balance="160.00")
    assert second.status_code == 200 and Decimal(second.json()["adjustment"]) == 0
    assert _account(client, checking)["last_reconciled_on"] == _later().isoformat()
    assert _balance_on(client, checking, _statement()) == Decimal("110.00")
    assert _balance_on(client, checking, _later()) == Decimal("160.00")


def test_an_earlier_statement_after_a_later_one_moves_the_later_day(
    seeded: dict[str, str], client: TestClient
) -> None:
    """The review's sequence 2: no refusal (decision 215). The earlier entry
    shifts every later day, which the answer's balance_today shows; reconciling
    the later date again posts what that takes. Reconcile oldest first."""
    checking = seeded["checking"]
    _post(client, "assets.checking", "50.00", _statement() + timedelta(days=2))
    later = _reconcile(client, checking, as_of=_later().isoformat(), statement_balance="160.00")
    assert Decimal(later.json()["adjustment"]) == Decimal("10.00")

    earlier = _reconcile(client, checking, statement_balance="110.00")
    assert earlier.status_code == 200, earlier.text
    body = earlier.json()
    assert Decimal(body["adjustment"]) == Decimal("10.00")
    assert Decimal(body["balance_today"]) == Decimal("170.00")
    assert body["last_reconciled_on"] == _later().isoformat()
    assert _balance_on(client, checking, _later()) == Decimal("170.00")
    assert _account(client, checking)["last_reconciled_on"] == _later().isoformat()

    again = _reconcile(client, checking, as_of=_later().isoformat(), statement_balance="160.00")
    assert Decimal(again.json()["adjustment"]) == Decimal("-10.00")
    assert _balance_on(client, checking, _statement()) == Decimal("110.00")
    assert _balance_on(client, checking, _later()) == Decimal("160.00")


def test_a_different_figure_for_the_same_date_posts_the_remaining_difference(
    seeded: dict[str, str], client: TestClient
) -> None:
    """The review's sequence 4: a typo, then the right figure. Both entries
    stand and need review; voiding the typo's and reconciling again is the
    cleaner path, and it posts only the true difference."""
    checking = seeded["checking"]
    typo = _reconcile(client, checking, statement_balance="2000.00").json()
    assert Decimal(typo["adjustment"]) == Decimal("1900.00")
    fixed = _reconcile(client, checking, statement_balance="102.00")
    assert fixed.status_code == 200, fixed.text
    assert Decimal(fixed.json()["adjustment"]) == Decimal("-1898.00")
    assert _balance_on(client, checking, _statement()) == Decimal("102.00")
    assert _adjustments_in_review(client) == 2

    # The owner's path instead: void both, reconcile once.
    for tx in (typo["adjustment_tx_id"], fixed.json()["adjustment_tx_id"]):
        voided = client.post(f"/transactions/{tx}/void", json={"reason": "other", "note": "typo"})
        assert voided.status_code == 200, voided.text
    assert _account(client, checking)["last_reconciled_on"] is None
    clean = _reconcile(client, checking, statement_balance="102.00").json()
    assert Decimal(clean["adjustment"]) == Decimal("2.00")
    assert _adjustments_in_review(client) == 1
    assert _account(client, checking)["last_reconciled_on"] == _statement().isoformat()


def test_reconcile_void_then_reconcile_again(seeded: dict[str, str], client: TestClient) -> None:
    """The review's sequence 5: voiding is the undo (no dead end), and it
    moves "last reconciled" back; restoring the void brings it back."""
    checking = seeded["checking"]
    first = _reconcile(client, checking, statement_balance="110.00").json()
    _reconcile(client, checking, as_of=_opened().isoformat(), statement_balance="100.00")
    assert _account(client, checking)["last_reconciled_on"] == _statement().isoformat()

    plug = first["adjustment_tx_id"]
    voided = client.post(f"/transactions/{plug}/void", json={"reason": "other", "note": "x"})
    assert voided.status_code == 200, voided.text
    assert "reconciliation_affected" not in voided.json()
    assert _account(client, checking)["last_reconciled_on"] == _opened().isoformat()
    assert _balance_on(client, checking, _statement()) == Decimal("100.00")

    restored = client.post(f"/transactions/{plug}/restore")
    assert restored.status_code == 200, restored.text
    assert _account(client, checking)["last_reconciled_on"] == _statement().isoformat()
    head = restored.json()["id"]
    again_voided = client.post(f"/transactions/{head}/void", json={"reason": "other", "note": "x"})
    assert again_voided.status_code == 200, again_voided.text
    assert _account(client, checking)["last_reconciled_on"] == _opened().isoformat()

    again = _reconcile(client, checking, statement_balance="110.00").json()
    assert Decimal(again["adjustment"]) == Decimal("10.00")
    assert again["last_reconciled_on"] == _statement().isoformat()
    assert _balance_on(client, checking, _statement()) == Decimal("110.00")


def test_a_backdated_row_after_a_reconcile_changes_nothing_about_it(
    seeded: dict[str, str], client: TestClient
) -> None:
    """The review's sequence 7: the register moves, nothing is re-checked or
    refused; reconciling the date again posts the difference that remains."""
    checking = seeded["checking"]
    assert _reconcile(client, checking, statement_balance="125.00").status_code == 200
    _post(client, "assets.checking", "10.00", _statement() - timedelta(days=1))
    assert _balance_on(client, checking, _statement()) == Decimal("135.00")
    assert _account(client, checking)["last_reconciled_on"] == _statement().isoformat()

    again = _reconcile(client, checking, statement_balance="125.00")
    assert again.status_code == 200, again.text
    assert Decimal(again.json()["adjustment"]) == Decimal("-10.00")
    assert _balance_on(client, checking, _statement()) == Decimal("125.00")


def test_pending_basis_and_posted_basis_differ_by_the_pending_rows(
    seeded: dict[str, str], client: TestClient
) -> None:
    checking = seeded["checking"]
    pending = _post(
        client, "assets.checking", "-30.00", _statement() - timedelta(days=1), status="pending"
    )

    posted = _reconcile(client, checking, statement_balance="100.00", dry_run=True).json()
    assert Decimal(posted["ledger_balance"]) == Decimal("100.00")
    assert Decimal(posted["adjustment"]) == 0

    inclusive = _reconcile(
        client, checking, statement_balance="100.00", basis="pending_inclusive", dry_run=True
    ).json()
    assert Decimal(inclusive["ledger_balance"]) == Decimal("70.00")
    assert Decimal(inclusive["adjustment"]) == Decimal("30.00")

    recorded = _reconcile(
        client, checking, statement_balance="70.00", basis="pending_inclusive"
    ).json()
    assert Decimal(recorded["adjustment"]) == 0

    # The pending row vanishes: the pending-inclusive balance on that date
    # moves back up by 30.00; the same figure again posts that difference.
    assert client.post(f"/transactions/{pending}/void").status_code == 200
    again = _reconcile(client, checking, statement_balance="70.00", basis="pending_inclusive")
    assert Decimal(again.json()["adjustment"]) == Decimal("-30.00")


def test_posted_then_pending_inclusive_on_one_date_posts_the_pending_amount(
    seeded: dict[str, str], client: TestClient
) -> None:
    """The review's sequence 8: a second basis on the same date is what the
    person told Purser, and posts the pending rows' amount."""
    checking = seeded["checking"]
    _post(client, "assets.checking", "-40.00", _statement() - timedelta(days=1), status="pending")
    posted = _reconcile(client, checking, statement_balance="100.00").json()
    assert Decimal(posted["adjustment"]) == 0
    inclusive = _reconcile(client, checking, statement_balance="100.00", basis="pending_inclusive")
    assert inclusive.status_code == 200, inclusive.text
    assert Decimal(inclusive.json()["adjustment"]) == Decimal("40.00")


def test_credit_card_statement_figure_is_converted_to_ledger_sign(
    seeded: dict[str, str], client: TestClient
) -> None:
    """A card statement prints the amount owed as a positive number; the
    ledger holds it negative. Passing the statement's 425.00 must not post a
    ~2x plug, and the entry's words keep the statement's sign."""
    card = seeded["card"]
    resp = _reconcile(client, card, statement_balance="425.00", note="November statement")
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert Decimal(result["statement_balance"]) == Decimal("425.00")
    assert Decimal(result["target_balance"]) == Decimal("-425.00")
    assert Decimal(result["ledger_balance"]) == Decimal("-400.00")
    assert Decimal(result["adjustment"]) == Decimal("-25.00")
    assert Decimal(result["balance_today"]) == Decimal("-425.00")
    assert _balance_on(client, card, _statement()) == Decimal("-425.00")
    detail = client.get(f"/transactions/{result['adjustment_tx_id']}").json()
    assert detail["description"] == (
        f"Reconciled to 425.00 on {_statement().isoformat()} (November statement)"
    )


def test_dry_run_equals_commit_and_writes_nothing(
    seeded: dict[str, str], client: TestClient, migrated_engine: Engine
) -> None:
    checking = seeded["checking"]
    before = {
        table: _count(migrated_engine, f"SELECT COUNT(*) FROM {table}")
        for table in ("transactions", "account_reconciliations", "events")
    }
    changes_before = _count(migrated_engine, "SELECT COUNT(*) FROM audit_log WHERE kind = 'change'")

    dry = _reconcile(client, checking, statement_balance="112.34", dry_run=True)
    assert dry.status_code == 200, dry.text
    dry_result = dry.json()
    assert dry_result["dry_run"] is True
    assert dry_result["reconciliation_id"] is None and dry_result["adjustment_tx_id"] is None
    for table, count in before.items():
        assert _count(migrated_engine, f"SELECT COUNT(*) FROM {table}") == count, table
    assert (
        _count(migrated_engine, "SELECT COUNT(*) FROM audit_log WHERE kind = 'change'")
        == changes_before
    )
    assert _account(client, checking)["last_reconciled_on"] is None

    committed = _reconcile(client, checking, statement_balance="112.34").json()
    computed = (
        "account_id",
        "as_of",
        "basis",
        "statement_balance",
        "target_balance",
        "ledger_balance",
        "adjustment",
        "category",
        "balance_today",
        "last_reconciled_on",
    )
    assert {k: dry_result[k] for k in computed} == {k: committed[k] for k in computed}
    assert Decimal(committed["adjustment"]) == Decimal("12.34")

    # A dry run of the same figure again answers what its repeat would: 0.
    replay = _reconcile(client, checking, statement_balance="112.34", dry_run=True).json()
    assert Decimal(replay["adjustment"]) == 0 and replay["reconciliation_id"] is None


def test_future_dates_are_rejected_and_today_is_accepted(
    seeded: dict[str, str], client: TestClient
) -> None:
    checking = seeded["checking"]
    future = today() + timedelta(days=1)  # the server reads the test's clock
    resp = _reconcile(client, checking, as_of=future.isoformat(), statement_balance="100.00")
    assert resp.status_code == 422
    assert "future" in resp.json()["detail"]
    ok = _reconcile(client, checking, as_of=today().isoformat(), statement_balance="100.00")
    assert ok.status_code == 200, ok.text


def test_only_open_real_accounts_reconcile(seeded: dict[str, str], client: TestClient) -> None:
    # A loan reconciles (decision 190): owed 1,000.00, posted against
    # equity.revaluation, never the adjustments category.
    loan = _reconcile(client, seeded["loan"], statement_balance="1000.00")
    assert loan.status_code in (200, 201), loan.text
    assert loan.json()["category"] == "equity.revaluation"
    assert Decimal(loan.json()["adjustment"]) == Decimal("-1000.00")
    category = _reconcile(client, seeded["category"], statement_balance="1.00")
    assert category.status_code == 422 and "category" in category.json()["detail"]
    missing = _reconcile(client, str(uuid.uuid4()), statement_balance="1.00")
    assert missing.status_code == 404
    bad_basis = _reconcile(client, seeded["checking"], statement_balance="1.00", basis="cleared")
    assert bad_basis.status_code == 422
    too_precise = _reconcile(client, seeded["checking"], statement_balance="1.00001")
    assert too_precise.status_code == 422

    resp = client.post(
        "/accounts", json={"name": "Wallet", "type": "cash", "path": "assets.wallet"}
    )
    assert resp.status_code == 201, resp.text
    wallet = resp.json()["id"]
    assert client.post(f"/accounts/{wallet}/close", json={}).status_code == 200
    closed = _reconcile(client, wallet, statement_balance="0.00")
    assert closed.status_code == 422 and "closed" in closed.json()["detail"]


def test_reconcile_requires_write_scope(seeded: dict[str, str], client: TestClient) -> None:
    resp = client.post("/tokens", json={"name": "reader", "scopes": ["read"]})
    raw = resp.json()["token"]
    resp = client.post(
        f"/accounts/{seeded['checking']}/reconcile",
        json={"as_of": _statement().isoformat(), "statement_balance": "100.00", "dry_run": True},
        headers={"Authorization": f"Bearer {raw}"},
    )
    assert resp.status_code == 403
    # The list of re-checked claims is gone (decision 215). Asked of the API
    # schema: with a built web app present, an unknown path serves the app.
    paths = client.get("/openapi.json").json()["paths"]
    assert "/accounts/{account_id}/reconcile" in paths
    assert "/accounts/{account_id}/reconciliations" not in paths


def test_loan_and_property_reconcile_and_undo_by_reversing(
    seeded: dict[str, str], client: TestClient
) -> None:
    """Property and loan go through the same function; their entry is a
    value change whose undo is reverse_value_change (void refuses it), and
    the note sits beside the figure."""
    loan = seeded["loan"]
    first = _reconcile(client, loan, statement_balance="1000.00", note="Lender statement")
    assert first.status_code == 200, first.text
    tx = first.json()["adjustment_tx_id"]
    detail = client.get(f"/transactions/{tx}").json()
    assert detail["description"] == (
        f"Reconciled to 1000.00 on {_statement().isoformat()} (Lender statement)"
    )
    refused = client.post(f"/transactions/{tx}/void", json={"reason": "other", "note": "try"})
    assert refused.status_code == 422 and "reverse_value_change" in str(refused.json()["detail"])
    assert _account(client, loan)["last_reconciled_on"] == _statement().isoformat()
    undone = client.post(f"/value-changes/{tx}/reverse")
    assert undone.status_code == 200, undone.text
    assert _account(client, loan)["last_reconciled_on"] is None
    assert _balance_on(client, loan, _statement()) == 0

    house = client.post(
        "/accounts", json={"name": "House", "type": "property", "path": "assets.house"}
    ).json()["id"]
    valued = _reconcile(client, house, statement_balance="250000.00")
    assert valued.status_code == 200 and valued.json()["category"] == "equity.revaluation"
    assert client.get(f"/transactions/{valued.json()['adjustment_tx_id']}").json()[
        "description"
    ] == (f"Reconciled to 250000.00 on {_statement().isoformat()}")


def test_values_entered_newest_first_leave_the_current_value_off(
    seeded: dict[str, str], client: TestClient
) -> None:
    """The review's sequence 2b, scaled down: a register of 590 throughout and
    values of 600 (oldest), 605 and 612.50 (newest). Entered newest first, each earlier
    entry shifts the later days, so the current value reads 637.50; in date
    order every value is right. Nothing refuses either: the docs say oldest
    first."""
    days = [_opened(), _statement(), _later()]
    values = ["600.00", "605.00", "612.50"]

    def asset(name: str) -> str:
        made = client.post(
            "/accounts", json={"name": name, "type": "property", "path": f"assets.{name.lower()}"}
        ).json()["id"]
        bought = client.post(
            f"/accounts/{made}/value-changes",
            json={"as_of": (_opened() - timedelta(days=5)).isoformat(), "amount": "590.00"},
        )
        assert bought.status_code == 201, bought.text
        return str(made)

    house = asset("Cabin")
    newest_first = list(zip(days, values, strict=True))[::-1]
    for on, value in newest_first:
        assert _reconcile(client, house, as_of=on.isoformat(), statement_balance=value).is_success
    assert _balance_on(client, house, today()) == Decimal("637.50")

    land = asset("Land")
    for on, value in zip(days, values, strict=True):
        assert _reconcile(client, land, as_of=on.isoformat(), statement_balance=value).is_success
    for on, value in zip(days, values, strict=True):
        assert _balance_on(client, land, on) == Decimal(value)


def test_audit_rows_and_event_payload(
    seeded: dict[str, str], client: TestClient, migrated_engine: Engine
) -> None:
    result = _reconcile(client, seeded["card"], statement_balance="425.00").json()
    with Session(migrated_engine) as session:
        change = session.execute(
            select(AuditLog).where(
                AuditLog.action == "account.reconcile", AuditLog.kind == "change"
            )
        ).scalar_one()
        assert change.entity_id == uuid.UUID(seeded["card"])
        assert change.before_after["before"] == {"last_reconciled_on": None}
        after = change.before_after["after"]
        assert after == {
            "reconciliation_id": result["reconciliation_id"],
            "as_of": _statement().isoformat(),
            "basis": "posted",
            "component": "balance",
            "statement_balance": "425.0000",
            "target_balance": "-425.0000",
            "ledger_balance": "-400.0000",
            "adjustment": "-25.0000",
            "adjustment_tx_id": result["adjustment_tx_id"],
            "last_reconciled_on": _statement().isoformat(),
            "cleared": [],
        }
        # The adjustment itself went through the create funnel's audit row.
        created = session.execute(
            select(AuditLog).where(
                AuditLog.action == "transaction.create",
                AuditLog.entity_id == uuid.UUID(result["adjustment_tx_id"]),
            )
        ).scalar_one()
        assert created.before_after["after"]["origin"] == "system"

        event = session.execute(
            select(Event).where(Event.type == "account.reconciled")
        ).scalar_one()
        assert event.entity_type == "account"
        assert event.entity_id == uuid.UUID(seeded["card"])
        assert event.payload == {
            "path": "liabilities.card",
            "currency": "USD",
            "reconciliation_id": result["reconciliation_id"],
            "as_of": _statement().isoformat(),
            "basis": "posted",
            "component": "balance",
            "statement_balance": "425.0000",
            "target_balance": "-425.0000",
            "ledger_balance": "-400.0000",
            "adjustment": "-25.0000",
            "adjustment_tx_id": result["adjustment_tx_id"],
        }


def test_adjustment_narrative_is_encrypted_at_rest(
    seeded: dict[str, str], client: TestClient, migrated_engine: Engine
) -> None:
    result = _reconcile(client, seeded["checking"], statement_balance="101.00").json()
    with migrated_engine.connect() as conn:
        encrypted = conn.execute(
            text("SELECT description_enc FROM transactions WHERE id = :t"),
            {"t": result["adjustment_tx_id"]},
        ).scalar_one()
    assert b"Reconciled to" not in bytes(encrypted)
    assert crypto.decrypt(bytes(encrypted)).startswith("Reconciled to 101.00 on")


def test_the_entry_words_show_extra_decimal_places_only_when_there_are_some() -> None:
    def outcome(figure: str) -> reconciliation.Outcome:
        zero = Decimal("0")
        return reconciliation.Outcome(
            account_id=uuid.uuid4(),
            component="balance",
            as_of=date(2026, 11, 30),
            basis="posted",
            statement_balance=Decimal(figure),
            target_balance=Decimal(figure),
            ledger_balance=zero,
            adjustment=Decimal(figure),
            category_path=None,
            balance_today=zero,
            last_reconciled_on=date(2026, 11, 30),
            reconciliation_id=None,
            adjustment_tx_id=None,
            dry_run=True,
        )

    assert reconciliation.description(outcome("220.0000"), None) == (
        "Reconciled to 220.00 on 2026-11-30"
    )
    assert reconciliation.description(outcome("-3.1250"), "fees") == (
        "Reconciled to -3.1250 on 2026-11-30 (fees)"
    )


# --------------------------------------------------------------------------
# Service level
# --------------------------------------------------------------------------


def _commit_token(session: Session, suffix: str) -> ApiToken:
    user = User(email=f"recon_{suffix}@example.com")
    session.add(user)
    session.flush()
    token = ApiToken(
        user_id=user.id, name=f"tok_{suffix}", token_hash=uuid.uuid4().hex, scopes=["write"]
    )
    session.add(token)
    session.flush()
    return token


def _setup(session: Session, *, type_: str = "checking") -> tuple[ApiToken, Account, Account]:
    suffix = uuid.uuid4().hex[:10]
    token = _commit_token(session, suffix)
    account = ledger.create_account(
        session,
        name=f"Acct {suffix}",
        type_=type_,
        path=f"assets.acct_{suffix}",
        actor_token_id=token.id,
    )
    category = ledger.ensure_category_path(
        session, f"expenses.seed_{suffix}", actor_token_id=token.id
    )
    return token, account, category


def _row(
    session: Session,
    token: ApiToken,
    account: Account,
    category: Account,
    amount: Decimal,
    on: date,
    status: core.Status = core.Status.POSTED,
) -> Transaction:
    return ledger.create_flat_transaction(
        session,
        account_ref=str(account.id),
        category_ref=str(category.id),
        amount=amount,
        date=on,
        payee_name="Synthetic Payee",
        requested_status=status,
        token=token,
    )


def test_statement_sign_conversion() -> None:
    to_ledger = reconciliation.to_ledger_sign
    assert to_ledger("checking", Decimal("10.00")) == Decimal("10.0000")
    assert to_ledger("checking", Decimal("-3.10")) == Decimal("-3.1000")
    assert to_ledger("credit_card", Decimal("10.00")) == Decimal("-10.0000")
    assert to_ledger("credit_card", Decimal("-10.00")) == Decimal("10.0000")  # credit balance
    assert to_ledger("loan", Decimal("1.00")) == Decimal("-1.0000")
    zero = to_ledger("credit_card", Decimal("0"))
    assert zero == 0 and str(zero) == "0.0000"  # never "-0.0000"
    for type_ in ("checking", "credit_card"):
        assert reconciliation.to_statement_sign(type_, to_ledger(type_, Decimal("7.25"))) == (
            Decimal("7.25")
        )


_amounts = st.decimals(
    min_value=Decimal("-500.00"),
    max_value=Decimal("500.00"),
    allow_nan=False,
    allow_infinity=False,
    places=2,
).filter(lambda d: d != 0)


class TestReconcileProperties:
    @settings(
        max_examples=25,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    @given(
        type_=st.sampled_from(["checking", "savings", "credit_card", "brokerage"]),
        rows=st.lists(
            st.tuples(
                st.integers(min_value=0, max_value=30),
                _amounts,
                st.sampled_from([core.Status.POSTED, core.Status.PENDING]),
            ),
            max_size=6,
        ),
        days_back=st.integers(min_value=0, max_value=30),
        statement=st.decimals(
            min_value=Decimal("-2000.00"),
            max_value=Decimal("2000.00"),
            allow_nan=False,
            allow_infinity=False,
            places=2,
        ),
        basis=st.sampled_from(reconciliation.BASES),
    )
    def test_dry_run_equals_commit_and_the_target_is_reached(
        self,
        db_session: Session,
        type_: str,
        rows: list[tuple[int, Decimal, core.Status]],
        days_back: int,
        statement: Decimal,
        basis: str,
    ) -> None:
        token, account, category = _setup(db_session, type_=type_)
        if type_ == "brokerage":
            account.holdings_source = "manual"
            account.balance_true_up = False  # feed holdings only (decision 119)
            db_session.flush()
        for back, amount, status in rows:
            _row(
                db_session, token, account, category, amount, today() - timedelta(days=back), status
            )
        as_of = today() - timedelta(days=days_back)
        kwargs: dict[str, Any] = {
            "account_id": account.id,
            "as_of": as_of,
            "statement_balance": statement,
            "component": "cash" if type_ == "brokerage" else "balance",
            "basis": basis,
            "token": token,
            "today": today(),
        }

        dry = reconciliation.reconcile(db_session, dry_run=True, **kwargs)
        done = reconciliation.reconcile(db_session, **kwargs)
        computed = (
            "as_of",
            "basis",
            "statement_balance",
            "target_balance",
            "ledger_balance",
            "adjustment",
            "category_path",
            "balance_today",
            "last_reconciled_on",
        )
        assert {k: getattr(dry, k) for k in computed} == {k: getattr(done, k) for k in computed}
        assert dry.reconciliation_id is None and done.reconciliation_id is not None

        target = reconciliation.to_ledger_sign(type_, statement)
        assert done.target_balance == target
        assert done.statement_balance == core.quantize(statement)
        assert done.adjustment == target - done.ledger_balance
        # The target is exact in the asked basis, and today moved by the entry.
        assert reconciliation.ledger_balance(db_session, account.id, as_of, basis) == target
        assert reconciliation.ledger_balance(db_session, account.id, today(), basis) == (
            done.balance_today
        )
        if done.adjustment == 0:
            assert done.adjustment_tx_id is None
        else:
            assert done.adjustment_tx_id is not None
            adjustment = ledger.get_transaction(db_session, done.adjustment_tx_id)
            assert adjustment.status == "posted" and adjustment.origin == "system"
            leg = next(p for p in adjustment.postings if p.account_id == account.id)
            assert Decimal(leg.amount) == done.adjustment
            assert sum(Decimal(p.amount) for p in adjustment.postings) == 0

        # The live pending-inclusive basis IS the stored running balance (§3.5).
        balances.recompute_running(db_session)
        assert reconciliation.ledger_balance(
            db_session, account.id, as_of, reconciliation.BASIS_PENDING_INCLUSIVE
        ) == balances.balance_asof(db_session, account.id, as_of)

        # The same figure again posts nothing and is recorded.
        again = reconciliation.reconcile(db_session, **kwargs)
        assert again.adjustment == 0 and again.adjustment_tx_id is None
        assert again.reconciliation_id not in (None, done.reconciliation_id)

    @settings(
        max_examples=25,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    @given(
        type_=st.sampled_from(["checking", "credit_card"]),
        rows=st.lists(st.tuples(st.integers(min_value=0, max_value=30), _amounts), max_size=4),
        ops=st.lists(
            st.one_of(
                st.tuples(
                    st.just("reconcile"),
                    st.integers(min_value=0, max_value=30),
                    st.decimals(
                        min_value=Decimal("-900.00"),
                        max_value=Decimal("900.00"),
                        allow_nan=False,
                        allow_infinity=False,
                        places=2,
                    ),
                    st.sampled_from(reconciliation.BASES),
                ),
                st.tuples(st.just("void"), st.integers(min_value=0, max_value=7)),
                st.tuples(st.just("restore"), st.integers(min_value=0, max_value=7)),
            ),
            min_size=1,
            max_size=8,
        ),
    )
    def test_any_sequence_of_reconciles_and_voids(
        self,
        db_session: Session,
        type_: str,
        rows: list[tuple[int, Decimal]],
        ops: list[tuple[Any, ...]],
    ) -> None:
        """Decision 215's invariant: any dates, any order, any repeats, and
        voids or restores of their entries in between. Nothing is refused;
        right after each reconcile the balance on its date in its basis is the
        figure; every balance is what the entries add up to; and "last
        reconciled" is the newest date among the reconciliations whose entry
        still counts."""
        from purser import lineage, voids

        token, account, category = _setup(db_session, type_=type_)
        for back, amount in rows:
            _row(db_session, token, account, category, amount, today() - timedelta(days=back))
        made: list[tuple[date, uuid.UUID | None]] = []  # (as_of, adjustment) per reconcile
        voided: set[uuid.UUID] = set()
        for op in ops:
            if op[0] == "reconcile":
                _, back, figure, basis = op
                as_of = today() - timedelta(days=back)
                done = reconciliation.reconcile(
                    db_session,
                    account_id=account.id,
                    as_of=as_of,
                    statement_balance=figure,
                    basis=basis,
                    token=token,
                    today=today(),
                )
                target = reconciliation.to_ledger_sign(type_, figure)
                assert reconciliation.ledger_balance(db_session, account.id, as_of, basis) == (
                    target
                )
                made.append((as_of, done.adjustment_tx_id))
                continue
            entries = [tx for _, tx in made if tx is not None]
            if not entries:
                continue
            tx_id = entries[op[1] % len(entries)]
            head = lineage.current_rows(db_session, [tx_id])[tx_id]
            if op[0] == "void" and tx_id not in voided:
                voids.void(db_session, tx_id=head, token=token, reason="other", note="test")
                voided.add(tx_id)
            elif op[0] == "restore" and tx_id in voided:
                voids.restore(db_session, tx_id=head, token=token)
                voided.discard(tx_id)

        standing = [on for on, tx in made if tx is None or tx not in voided]
        expected = {account.id: max(standing)} if standing else {}
        assert reconciliation.last_reconciled(db_session, [account.id]) == expected

        balances.recompute_running(db_session)
        for back in (0, 10, 20, 30):
            on = today() - timedelta(days=back)
            assert reconciliation.ledger_balance(
                db_session, account.id, on, reconciliation.BASIS_PENDING_INCLUSIVE
            ) == balances.balance_asof(db_session, account.id, on)
        unbalanced = db_session.execute(
            text(
                "SELECT t.id FROM transactions t JOIN postings p ON p.transaction_id = t.id "
                "WHERE t.status IN ('pending', 'posted') "
                "GROUP BY t.id, p.currency HAVING SUM(p.amount) <> 0"
            )
        ).all()
        assert unbalanced == []


def test_ledger_balances_batch_matches_single_points(clean_db: None, db_session: Session) -> None:
    token, account, category = _setup(db_session)
    _, other, other_category = _setup(db_session)
    _row(db_session, token, account, category, Decimal("50.00"), today() - timedelta(days=9))
    _row(
        db_session,
        token,
        account,
        category,
        Decimal("-5.00"),
        today() - timedelta(days=4),
        core.Status.PENDING,
    )
    _row(db_session, token, other, other_category, Decimal("7.00"), today() - timedelta(days=2))
    points = [
        (account.id, today() - timedelta(days=10)),
        (account.id, today() - timedelta(days=9)),
        (account.id, today()),
        (other.id, today()),
    ]
    batch = reconciliation.ledger_balances(db_session, points)
    assert batch[(account.id, today() - timedelta(days=10))] == {
        "posted": Decimal("0"),
        "pending_inclusive": Decimal("0"),
    }
    assert batch[(account.id, today() - timedelta(days=9))]["posted"] == Decimal("50.00")
    assert batch[(account.id, today())] == {
        "posted": Decimal("50.00"),
        "pending_inclusive": Decimal("45.00"),
    }
    assert batch[(other.id, today())]["posted"] == Decimal("7.00")
    for account_id, as_of in points:
        for basis in reconciliation.BASES:
            single = reconciliation.ledger_balance(db_session, account_id, as_of, basis)
            assert single == batch[(account_id, as_of)][basis]


def test_an_adjustment_never_settles_an_expected_bill(clean_db: None, db_session: Session) -> None:
    """origin=system would put the adjustment in the matcher's pool (§5) —
    it is excluded explicitly there."""
    token, account, category = _setup(db_session)
    _row(db_session, token, account, category, Decimal("100.00"), _opened())
    expected = _row(
        db_session, token, account, category, Decimal("-42.00"), _statement(), core.Status.EXPECTED
    )
    done = reconciliation.reconcile(
        db_session,
        account_id=account.id,
        as_of=_statement(),
        statement_balance=Decimal("58.00"),
        token=token,
        today=today(),
    )
    assert done.adjustment == Decimal("-42.00")  # same amount, same date as the bill
    matching.run_matching(db_session)
    assert (
        db_session.execute(select(Match).where(Match.posted_id == done.adjustment_tx_id)).first()
        is None
    )
    assert db_session.get(Transaction, expected.id).status == "pending"  # type: ignore[union-attr]
    assert done.adjustment_tx_id is not None
    assert review.review_reasons(db_session, [done.adjustment_tx_id]) == {
        done.adjustment_tx_id: review.REASON_ADJUSTMENT
    }


def test_delete_account_removes_its_reconciliations(clean_db: None, db_session: Session) -> None:
    token, account, category = _setup(db_session)
    _row(db_session, token, account, category, Decimal("100.00"), _opened())
    # Two on one date are fine now (decision 215).
    for as_of, figure in [(_statement(), "110.00"), (_statement(), "110.00"), (_later(), "110.00")]:
        reconciliation.reconcile(
            db_session,
            account_id=account.id,
            as_of=as_of,
            statement_balance=Decimal(figure),
            token=token,
            today=today(),
        )
    plan = account_delete.preflight(db_session, account)
    assert plan["reconciliations"] == 3
    summary = account_delete.execute_delete(db_session, account, actor_token_id=token.id)
    assert summary["reconciliations_deleted"] == 3
    remaining = db_session.execute(
        select(func.count())
        .select_from(AccountReconciliation)
        .where(AccountReconciliation.account_id == account.id)
    ).scalar_one()
    assert remaining == 0


@pytest.mark.parametrize("type_", ["checking", "brokerage"])
def test_concurrent_reconciles_serialize_on_the_account(
    clean_db: None, migrated_engine: Engine, type_: str
) -> None:
    """Two callers racing the same reconcile: the second waits on the
    account row lock, then reads the first's committed entry and posts
    nothing — two records, one adjustment."""
    sessionmaker = purser.db.get_sessionmaker()
    with sessionmaker() as setup:
        token, account, category = _setup(setup, type_=type_)
        if type_ == "brokerage":
            account.holdings_source = "manual"
            account.balance_true_up = False  # feed holdings only (decision 119)
            setup.flush()
        _row(setup, token, account, category, Decimal("100.00"), _opened())
        setup.commit()
        token_id, account_id = token.id, account.id

    request: dict[str, Any] = {
        "account_id": account_id,
        "component": "cash" if type_ == "brokerage" else "balance",
        "as_of": _statement(),
        "statement_balance": Decimal("125.00"),
        "today": today(),
    }
    outcomes: dict[str, Any] = {}
    first = sessionmaker()
    try:
        outcomes["first"] = reconciliation.reconcile(
            first, token=first.get(ApiToken, token_id), **request
        )

        def contender() -> None:
            with sessionmaker() as second:
                outcomes["second"] = reconciliation.reconcile(
                    second, token=second.get(ApiToken, token_id), **request
                )
                second.commit()

        thread = threading.Thread(target=contender)
        thread.start()
        thread.join(timeout=1.0)
        assert thread.is_alive(), "the contender should be waiting on the account lock"
        first.commit()
    finally:
        first.close()
    thread.join(timeout=15)
    assert not thread.is_alive()

    assert outcomes["first"].adjustment == Decimal("25.00")
    assert outcomes["second"].adjustment == 0
    assert outcomes["second"].adjustment_tx_id is None
    assert (
        _count(
            migrated_engine,
            "SELECT COUNT(*) FROM account_reconciliations WHERE account_id = :a",
            a=str(account_id),
        )
        == 2
    )
    assert (
        _count(
            migrated_engine,
            "SELECT COUNT(*) FROM transactions WHERE origin = 'system' AND date = :d",
            d=_statement(),
        )
        == 1
    )


# --------------------------------------------------------------------------
# Migrations 0028 and 0102 (scratch database, never the suite's)
# --------------------------------------------------------------------------


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_reconcile_mig WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_reconcile_mig"))
    admin.dispose()
    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_reconcile_mig"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _schema(engine: sa.Engine) -> tuple[set[str], set[str]]:
    with engine.connect() as conn:
        tables = set(
            conn.execute(
                sa.text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            ).scalars()
        )
        columns = set(
            conn.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'accounts'"
                )
            ).scalars()
        )
    return tables, columns


def test_migration_0028_round_trips(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0028")
    tables, columns = _schema(engine)
    assert "account_reconciliations" in tables and "reconciled_through" in columns

    with engine.begin() as conn:
        account = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, path) VALUES ('Checking', 'checking',"
                " 'assets.checking') RETURNING id"
            )
        ).scalar_one()
        conn.execute(
            sa.text(
                "INSERT INTO account_reconciliations (account_id, as_of, target_balance,"
                " adjustment) VALUES (:a, :d, 100, 0)"
            ),
            {"a": account, "d": _statement()},
        )
    # A nonzero adjustment must name its transaction (the shape CHECK) ...
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO account_reconciliations (account_id, as_of, target_balance,"
                " adjustment) VALUES (:a, :d, 100, 5)"
            ),
            {"a": account, "d": _later()},
        )
    # ... and one reconciliation per account and date, whatever the basis.
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO account_reconciliations (account_id, as_of, basis,"
                " target_balance, adjustment) VALUES (:a, :d, 'pending_inclusive', 100, 0)"
            ),
            {"a": account, "d": _statement()},
        )

    command.downgrade(cfg, "0027")
    tables, columns = _schema(engine)
    assert "account_reconciliations" not in tables and "reconciled_through" not in columns

    command.upgrade(cfg, "0028")
    tables, columns = _schema(engine)
    assert "account_reconciliations" in tables and "reconciled_through" in columns


def test_migration_0102_keeps_every_balance_and_the_marker(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    """0102 on a ledger with several reconciliations per account, some
    accepted, some whose adjustment was voided: no balance moves, and "last
    reconciled" is the old marker, except where the newest reconciliation's
    adjustment was voided (it no longer stands, decision 215). The downgrade
    brings the marker back and refuses while two records share a date."""
    from purser import voids

    cfg, engine = scratch_db
    command.upgrade(cfg, "head")
    d1, d2, d3 = _opened() + timedelta(days=2), _statement(), _later()
    with Session(engine) as session:
        token, steady, category = _setup(session)
        _, voided_last, other_category = _setup(session)
        _, never, _ = _setup(session)
        for account, cat in ((steady, category), (voided_last, other_category)):
            _row(session, token, account, cat, Decimal("100.00"), _opened())
            _row(session, token, account, cat, Decimal("-30.00"), d2 - timedelta(days=1))

        def reconcile(account: Account, on: date, figure: str) -> reconciliation.Outcome:
            return reconciliation.reconcile(
                session,
                account_id=account.id,
                as_of=on,
                statement_balance=Decimal(figure),
                token=token,
                today=today(),
            )

        accepted = reconcile(steady, d1, "105.00")
        assert accepted.adjustment_tx_id is not None
        reconciliation.accept_adjustment(session, tx_id=accepted.adjustment_tx_id, token=token)
        plug = reconcile(steady, d2, "80.00")
        assert plug.adjustment_tx_id is not None
        voids.void(session, tx_id=plug.adjustment_tx_id, token=token, reason="other", note="x")
        reconcile(steady, d3, "75.00")
        reconcile(voided_last, d1, "100.00")
        last = reconcile(voided_last, d2, "90.00")
        assert last.adjustment_tx_id is not None
        voids.void(session, tx_id=last.adjustment_tx_id, token=token, reason="other", note="x")
        session.commit()
        ids = {"steady": steady.id, "voided_last": voided_last.id, "never": never.id}
    points = [(i, on) for i in ids.values() for on in (_opened(), d1, d2, d3, today())]

    def balances_now() -> dict[tuple[uuid.UUID, date], dict[str, Decimal]]:
        with Session(engine) as session:
            return reconciliation.ledger_balances(session, points)

    before = balances_now()
    command.downgrade(cfg, "0097")
    with engine.connect() as conn:
        marker = dict(
            conn.execute(
                sa.text("SELECT id, reconciled_through FROM accounts WHERE id = ANY(:ids)"),
                {"ids": list(ids.values())},
            ).all()
        )
        conn.execute(
            sa.text(
                "INSERT INTO webhook_subscriptions (url, event_types) VALUES"
                " ('https://hooks.example.com/a',"
                "  ARRAY['account.reconciliation_withdrawn', 'account.reconciled']),"
                " ('https://hooks.example.com/b', ARRAY['account.reconciliation_withdrawn'])"
            )
        )
        conn.commit()
    assert marker == {ids["steady"]: d3, ids["voided_last"]: d2, ids["never"]: None}
    assert balances_now() == before

    command.upgrade(cfg, "head")
    _, columns = _schema(engine)
    assert "reconciled_through" not in columns
    assert balances_now() == before
    with Session(engine) as session:
        assert reconciliation.last_reconciled(session, ids.values()) == {
            ids["steady"]: d3,  # the old marker
            ids["voided_last"]: d1,  # its newest stood no longer
        }
    with engine.connect() as conn:
        hooks = dict(
            conn.execute(sa.text("SELECT url, event_types FROM webhook_subscriptions")).all()
        )
    assert hooks == {
        "https://hooks.example.com/a": ["account.reconciled"],
        "https://hooks.example.com/b": [],
    }

    # The same date again (a retry): two records on it, and the downgrade
    # refuses rather than lose one.
    with Session(engine) as session:
        token = session.execute(select(ApiToken)).scalars().first()
        assert token is not None
        reconciliation.reconcile(
            session,
            account_id=ids["steady"],
            as_of=d3,
            statement_balance=Decimal("75.00"),
            token=token,
            today=today(),
        )
        session.commit()
    with pytest.raises(sa.exc.DBAPIError, match="two or more records"):
        command.downgrade(cfg, "0097")


def test_manual_brokerage_reconciles_cash_without_touching_investments(
    seeded: dict[str, str], admin_client: TestClient, migrated_engine: Engine
) -> None:
    client = admin_client
    created = client.post(
        "/accounts",
        json={
            "name": "Plan",
            "type": "brokerage",
            "path": "assets.plan",
        },
    )
    assert created.status_code == 201, created.text
    aid = created.json()["id"]
    cash = {"statement_balance": "25", "component": "cash"}
    # Both implicit total and explicit cash on feed-sourced accounts refuse.
    assert _reconcile(client, aid, statement_balance="25").status_code == 422
    assert _reconcile(client, aid, **cash).status_code == 422
    assert client.patch(f"/accounts/{aid}", json={"holdings_source": "manual"}).status_code == 200
    assert _reconcile(client, aid, statement_balance="25").status_code == 422
    assert _reconcile(client, seeded["checking"], **cash).status_code == 422
    assert _reconcile(client, aid, statement_balance="25", component="total").status_code == 422
    _post(client, "assets.plan", "-100", _opened())
    pos = client.post(
        f"/accounts/{aid}/positions",
        json={
            "symbol": "SYN",
            "quantity": "10",
            "as_of": _opened().isoformat(),
        },
    )
    assert pos.status_code == 201, pos.text
    price = client.post(
        "/prices", json={"symbol": "SYN", "date": _statement().isoformat(), "close": "100"}
    )
    assert price.status_code in (200, 201), price.text
    award_body = {
        "as_of": _statement().isoformat(),
        "captured_at": now().isoformat(),
        "completeness": "complete",
        "awards": [
            {
                "symbol": "SYN",
                "grant_ref": "SYN-G1",
                "granted_on": _opened().isoformat(),
                "granted_quantity": "50",
                "vested_quantity": "0",
                "schedule": [
                    {"vest_date": (today() + timedelta(days=30)).isoformat(), "quantity": "50"}
                ],
            }
        ],
    }
    preview = client.post(f"/accounts/{aid}/award-captures", json=award_body)
    assert preview.status_code == 200, preview.text
    done_award = client.post(
        f"/accounts/{aid}/award-captures",
        json={
            **award_body,
            "dry_run": False,
            "expect_hash": preview.json()["plan_hash"],
        },
    )
    assert done_award.status_code == 200, done_award.text
    positions_before = client.get(f"/accounts/{aid}/positions").json()
    awards_before = client.get(f"/accounts/{aid}/awards?include_vests=true").json()
    tx_before = _count(migrated_engine, "SELECT COUNT(*) FROM transactions")
    dry = _reconcile(client, aid, dry_run=True, **cash)
    assert dry.status_code == 200, dry.text
    assert dry.json()["component"] == "cash"
    assert Decimal(dry.json()["adjustment"]) == Decimal("125")
    assert _count(migrated_engine, "SELECT COUNT(*) FROM transactions") == tx_before
    done = _reconcile(client, aid, **cash)
    assert done.status_code == 200, done.text
    repeat = _reconcile(client, aid, **cash).json()
    assert Decimal(repeat["adjustment"]) == 0 and repeat["adjustment_tx_id"] is None
    assert _count(migrated_engine, "SELECT COUNT(*) FROM transactions") == tx_before + 1
    account = client.get(f"/accounts/{aid}").json()
    assert Decimal(account["balance"]) == Decimal("1025")
    assert account["last_reconciled_on"] == _statement().isoformat()
    assert done.json()["component"] == "cash"
    assert Decimal(done.json()["balance_today"]) == Decimal("25")
    assert not account["feed_balance_is_cash"]
    assert client.get(f"/accounts/{aid}/positions").json() == positions_before
    assert client.get(f"/accounts/{aid}/awards?include_vests=true").json() == awards_before
    worth = client.get("/networth").json()
    row = next(r for r in worth["breakdown"] if r["path"] == "assets.plan")
    assert Decimal(row["value"]) == Decimal("1025")
    tx = client.get(f"/transactions/{done.json()['adjustment_tx_id']}").json()
    assert tx["origin"] == "system" and tx["needs_review"]
    assert sum(Decimal(p["amount"]) for p in tx["postings"]) == 0
    assert client.post(
        "/prices", json={"symbol": "SYN", "date": _statement().isoformat(), "close": "110"}
    ).status_code in (200, 201)
    # A price moves the holdings, never the cash: nothing to post.
    assert Decimal(_reconcile(client, aid, **cash).json()["adjustment"]) == 0
    _post(client, "assets.plan", "3", _statement())
    moved = _reconcile(client, aid, **cash)
    assert moved.status_code == 200 and Decimal(moved.json()["adjustment"]) == Decimal("-3")


def test_payroll_plan_contributions_held_until_the_purchase_date(
    seeded: dict[str, str], admin_client: TestClient
) -> None:
    """The recipe in how-to/manual-holdings, "Pay held for a purchase plan"
    (#912): the paychecks' contributions wait in an account of their own, so
    the brokerage's cash reconciles to the broker's figure before the
    purchase, and a transfer plus a cash-funded buy on the purchase date
    leaves both in step. Net worth counts the money throughout."""
    client = admin_client
    assert client.post(
        "/categories",
        json={"name": "Salary", "type": "category_income", "path": "income.salary"},
    ).is_success
    plan = client.post(
        "/accounts", json={"name": "Plan", "type": "brokerage", "path": "assets.plan"}
    ).json()["id"]
    assert client.patch(f"/accounts/{plan}", json={"holdings_source": "manual"}).is_success
    held = client.post(
        "/accounts",
        json={"name": "Plan contributions", "type": "cash", "path": "assets.plan-held"},
    )
    assert held.status_code == 201, held.text
    held_id = held.json()["id"]
    _post(client, "assets.plan", "25.00", _opened())
    position = client.post(
        f"/accounts/{plan}/positions",
        json={"symbol": "SYN", "quantity": "10", "as_of": _opened().isoformat()},
    )
    assert position.status_code == 201, position.text
    assert client.post(
        "/prices", json={"symbol": "SYN", "date": _opened().isoformat(), "close": "100.00"}
    ).is_success

    def networth() -> Decimal:
        return Decimal(client.get("/networth").json()["net_worth"])

    before = networth()
    for days in (2, 5):
        pay = _post(client, "assets.checking", "1500.00", _opened() + timedelta(days=days))
        split = client.put(
            f"/transactions/{pay}/split",
            json={
                "lines": [
                    {"category": "income.salary", "amount": "2000.00"},
                    {"category": "[assets.plan-held]", "amount": "-500.00"},
                ]
            },
        )
        assert split.status_code == 200, split.text
    assert networth() == before + Decimal("4000.00")
    assert Decimal(client.get(f"/accounts/{held_id}").json()["balance"]) == Decimal("1000.00")

    # Before the purchase: the broker's cash (25.00) is Purser's.
    cash = {"statement_balance": "25.00", "component": "cash"}
    dry = _reconcile(client, plan, dry_run=True, **cash)
    assert dry.status_code == 200, dry.text
    assert Decimal(dry.json()["adjustment"]) == 0

    # The purchase date: the transfer, then the buy funded from cash.
    moved = client.post(
        "/transactions/transfer",
        json={
            "from_account": "assets.plan-held",
            "to_account": "assets.plan",
            "amount": "1000.00",
            "date": _statement().isoformat(),
            "status": "posted",
        },
    )
    assert moved.status_code == 201, moved.text
    bought = client.post(
        f"/positions/{position.json()['id']}/events",
        json={
            "kind": "buy",
            "occurred_on": _statement().isoformat(),
            "quantity": "10",
            "price": "100.00",
            "funded_from": "cash",
        },
    )
    assert bought.status_code in (200, 201), bought.text
    assert Decimal(client.get(f"/accounts/{held_id}").json()["balance"]) == 0
    done = _reconcile(client, plan, as_of=_later().isoformat(), **cash)
    assert done.status_code == 200, done.text
    assert Decimal(done.json()["adjustment"]) == 0
    # Bought at the market price: the money moved into shares, nothing more.
    assert networth() == before + Decimal("4000.00")


# --------------------------------------------------------------------------
# A reconciliation's adjustment is voided like any entry (#914, decisions 198
# and 215): that is how a reconciliation is taken back
# --------------------------------------------------------------------------


def _adjustments_in_review(client: TestClient) -> int:
    return int(client.get("/transactions/review-summary").json()["reconciliation_adjustments"])


def test_an_adjustment_is_voided_and_restored_like_any_entry(
    seeded: dict[str, str], client: TestClient
) -> None:
    """#914's own case: a reconcile posts 120.00 for a dividend the register
    did not have; the real dividend is recorded later, so the day reads
    120.00 high; voiding the adjustment puts it right, and restoring it
    undoes exactly that. An accepted adjustment is voided the same way."""
    checking = seeded["checking"]
    first = _reconcile(client, checking, statement_balance="220.00")
    assert first.status_code == 200 and Decimal(first.json()["adjustment"]) == Decimal("120.00")
    adjustment = first.json()["adjustment_tx_id"]
    assert _adjustments_in_review(client) == 1
    accepted = client.post(f"/transactions/{adjustment}/accept-adjustment", json={})
    assert accepted.status_code == 200, accepted.text
    assert _adjustments_in_review(client) == 0

    _post(client, "assets.checking", "120.00", _statement() - timedelta(days=5))
    assert _balance_on(client, checking, _statement()) == Decimal("340.00")

    voided = client.post(
        f"/transactions/{adjustment}/void",
        json={"reason": "other", "note": "the dividend is recorded now"},
    )
    assert voided.status_code == 200, voided.text
    assert _balance_on(client, checking, _statement()) == Decimal("220.00")
    assert _account(client, checking)["last_reconciled_on"] is None
    assert _adjustments_in_review(client) == 0  # a void row never needs review

    restored = client.post(f"/transactions/{adjustment}/restore")
    assert restored.status_code == 200, restored.text
    assert _balance_on(client, checking, _statement()) == Decimal("340.00")
    assert _account(client, checking)["last_reconciled_on"] == _statement().isoformat()


class TestVoidAndRestoreAnAdjustment:
    @settings(
        max_examples=25,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    @given(
        type_=st.sampled_from(["checking", "savings", "credit_card"]),
        rows=st.lists(st.tuples(st.integers(min_value=0, max_value=30), _amounts), max_size=5),
        days_back=st.integers(min_value=0, max_value=30),
        statement=st.decimals(
            min_value=Decimal("-2000.00"),
            max_value=Decimal("2000.00"),
            allow_nan=False,
            allow_infinity=False,
            places=2,
        ),
        basis=st.sampled_from(reconciliation.BASES),
    )
    def test_void_then_restore_puts_every_balance_back(
        self,
        db_session: Session,
        type_: str,
        rows: list[tuple[int, Decimal]],
        days_back: int,
        statement: Decimal,
        basis: str,
    ) -> None:
        """Whatever the register and the statement: voiding a
        reconciliation's adjustment moves the balance on its date by exactly
        the adjustment and takes the reconciliation out of "last
        reconciled", and restoring it returns every balance and the date to
        where they were."""
        from purser import voids

        token, account, category = _setup(db_session, type_=type_)
        for back, amount in rows:
            _row(db_session, token, account, category, amount, today() - timedelta(days=back))
        as_of = today() - timedelta(days=days_back)
        done = reconciliation.reconcile(
            db_session,
            account_id=account.id,
            as_of=as_of,
            statement_balance=statement,
            basis=basis,
            token=token,
            today=today(),
        )
        if done.adjustment_tx_id is None:
            return

        from purser import networth
        from purser.models import Posting

        adjustment_row = ledger.get_transaction(db_session, done.adjustment_tx_id)
        category_id = next(
            p.account_id for p in adjustment_row.postings if p.account_id != account.id
        )

        def state() -> dict[str, object]:
            """Every figure the adjustment moves: the reconciled basis and the
            live balances, the stored running balances (as the commit hook
            recomputes them), net worth on and after its date, the adjustment
            category's total, and "last reconciled"."""
            balances.recompute_running(db_session)
            return {
                "as_of": reconciliation.ledger_balance(db_session, account.id, as_of, basis),
                "posted": reconciliation.ledger_balance(
                    db_session, account.id, today(), reconciliation.BASIS_POSTED
                ),
                "pending": reconciliation.ledger_balance(
                    db_session, account.id, today(), reconciliation.BASIS_PENDING_INCLUSIVE
                ),
                "running_as_of": balances.balance_asof(db_session, account.id, as_of),
                "running_today": balances.balance_asof(db_session, account.id, today()),
                "net_worth_as_of": networth.net_worth_at(db_session, as_of)["net_worth"],
                "net_worth_today": networth.net_worth_at(db_session, today())["net_worth"],
                "category": db_session.scalar(
                    select(func.coalesce(func.sum(Posting.amount), 0)).where(
                        Posting.account_id == category_id
                    )
                ),
                "last": reconciliation.last_reconciled(db_session, [account.id]),
            }

        before = state()
        assert before["last"] == {account.id: as_of}
        voids.void(
            db_session,
            tx_id=done.adjustment_tx_id,
            token=token,
            reason="other",
            note="synthetic",
        )
        after_void = state()
        assert after_void["as_of"] == before["as_of"] - done.adjustment  # type: ignore[operator]
        assert after_void["running_today"] == (
            before["running_today"] - done.adjustment  # type: ignore[operator]
        )
        assert after_void["last"] == {}
        voids.restore(db_session, tx_id=done.adjustment_tx_id, token=token)
        assert state() == before
