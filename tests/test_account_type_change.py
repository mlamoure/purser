"""An account's type can change among checking, savings and cash (#1489, decision 415).

The three behave alike everywhere Purser reads a type, so `PATCH
/accounts/{id}` takes `type` among them and the change moves nothing in the
ledger: the balance, the floor and the postings stay as they were. A credit
card, loan, property or brokerage account keeps the type it was created with,
and no account becomes one of those (422 naming the three). The change is
audited like every account update. The MCP side lives in tests/test_mcp.py.
"""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser.models import AuditLog
from tests.conftest import today


@pytest.fixture
def seeded(admin_client: TestClient) -> dict[str, str]:
    """A checking account with a floor and one posted row, a card and a category."""

    def make(endpoint: str, body: dict[str, object]) -> str:
        resp = admin_client.post(endpoint, json=body)
        assert resp.status_code == 201, resp.text
        return str(resp.json()["id"])

    ids = {
        "checking": make(
            "/accounts",
            {
                "name": "Checking",
                "type": "checking",
                "path": "assets.checking",
                "min_balance": "500.00",
            },
        ),
        "card": make(
            "/accounts", {"name": "Card", "type": "credit_card", "path": "liabilities.card"}
        ),
    }
    make("/categories", {"name": "Groceries", "type": "category_expense", "path": "expenses"})
    resp = admin_client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "amount": "-42.50",
            "date": today().isoformat(),
            "payee": "Corner Market",
            "category": "expenses",
            "status": "posted",
        },
    )
    assert resp.status_code == 201, resp.text
    return ids


def _type_audits(db_session: Session, account_id: str) -> list[tuple[object, object]]:
    rows = db_session.execute(
        select(AuditLog)
        .where(AuditLog.action == "account.update", AuditLog.entity_id == uuid.UUID(account_id))
        .order_by(AuditLog.at)
    ).scalars()
    return [(r.before_after["before"]["type"], r.before_after["after"]["type"]) for r in rows]


def test_checking_becomes_savings_then_cash_and_nothing_else_moves(
    seeded: dict[str, str], client: TestClient, db_session: Session
) -> None:
    url = f"/accounts/{seeded['checking']}"
    before = client.get(url).json()
    for new in ("savings", "cash", "checking"):
        resp = client.patch(url, json={"type": new})
        assert resp.status_code == 200, resp.text
        assert resp.json()["type"] == new
        after = client.get(url).json()
        # Only the type changes: the balance, the floor and the path stay.
        assert {k: after[k] for k in ("balance", "min_balance", "path", "name")} == {
            k: before[k] for k in ("balance", "min_balance", "path", "name")
        }
    assert _type_audits(db_session, seeded["checking"]) == [
        ("checking", "savings"),
        ("savings", "cash"),
        ("cash", "checking"),
    ]


def test_absent_type_leaves_it_and_the_same_type_is_accepted(
    seeded: dict[str, str], client: TestClient
) -> None:
    url = f"/accounts/{seeded['checking']}"
    assert client.patch(url, json={"name": "Everyday"}).json()["type"] == "checking"
    assert client.patch(url, json={"type": "checking"}).json()["type"] == "checking"


@pytest.mark.parametrize(
    "new", ["credit_card", "loan", "property", "brokerage", "category_expense"]
)
def test_a_cash_account_cannot_become_another_type(
    seeded: dict[str, str], client: TestClient, db_session: Session, new: str
) -> None:
    resp = client.patch(f"/accounts/{seeded['checking']}", json={"type": new})
    assert resp.status_code == 422, resp.text
    for name in ("checking", "savings", "cash"):
        assert name in resp.text
    assert client.get(f"/accounts/{seeded['checking']}").json()["type"] == "checking"
    assert _type_audits(db_session, seeded["checking"]) == []


def test_a_card_keeps_its_type(
    seeded: dict[str, str], client: TestClient, db_session: Session
) -> None:
    resp = client.patch(f"/accounts/{seeded['card']}", json={"type": "checking"})
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert "cash, checking, savings" in detail and "credit_card account" in detail
    assert client.get(f"/accounts/{seeded['card']}").json()["type"] == "credit_card"
    assert _type_audits(db_session, seeded["card"]) == []
