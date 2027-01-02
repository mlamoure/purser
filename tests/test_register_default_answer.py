"""The whole default answer of ``GET /transactions``, pinned (#1589).

``test_register_sort.py`` pins the default order; this pins the bytes: every
field of every row, the paging fields and the order, for one small fixed
ledger with one row of each shape. The fixture was written by the code before
``sort`` existed, so a read that names no sort answers what it always did.
Ids are random and creation times are the database's clock, so each, a cursor,
which holds both, and the day a not cleared row was entered, is replaced by
the order in which it first appears; nothing else is touched.

A change that means to alter the answer regenerates the fixture and reviews
its diff:

    PURSER_REGEN_REGISTER_FIXTURE=1 uv run pytest tests/test_register_default_answer.py

Synthetic data only.
"""

import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser import db
from purser.ledger import create_account
from purser.models import Connection
from tests.conftest import PinnedClock

FIXTURE = Path(__file__).parent / "fixtures" / "register_default_answer.json"
REGENERATE = os.environ.get("PURSER_REGEN_REGISTER_FIXTURE") == "1"
NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)
CHECKING, SAVINGS = "assets.pin_checking", "assets.pin_savings"
FOOD, HOME = "expenses.pin_food", "expenses.pin_home"
UUID_PATTERN = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
ID_OR_INSTANT = re.compile(
    r'(?<="next_cursor":")(?P<cursor>[^"]+)|(?<="clearing_date":")(?P<entered>[^"]+)|'
    rf'(?<="account_id":")(?P<account>{UUID_PATTERN})|(?P<id>{UUID_PATTERN})|\d{{4}}-\d\d-\d\dT[\d:.]+Z'
)

READS: dict[str, dict[str, Any]] = {
    "every account": {},
    "one account": {"account": CHECKING},
    "the other account": {"account": SAVINGS},
    "a category": {"account": FOOD},
    "a page from the middle": {"account": CHECKING, "limit": 3, "offset": 2},
    "a page without its count": {"account": CHECKING, "limit": 3, "include_total": False},
    "a search": {"q": "corner"},
    "a search in an account": {"account": CHECKING, "q": "is:debit"},
    "every status": {
        "account": CHECKING,
        "status": ["pending", "posted", "expected", "void"],
        "include_voided": True,
    },
    "not cleared": {"account": CHECKING, "status": "unmatched"},
}


def _ok(response: Any) -> Any:
    assert response.status_code < 300, response.text
    return response.json()


@pytest.fixture
def fixed_day(pinned_clock: PinnedClock) -> None:
    pinned_clock.set(NOW)


@pytest.fixture
def ledger(fixed_day: None, admin_client: TestClient) -> TestClient:
    client = admin_client

    def day(ago: int) -> str:
        return (NOW.date() - timedelta(days=ago)).isoformat()

    def row(amount: str, ago: int, category: str = FOOD, **over: Any) -> str:
        body = {
            "account": CHECKING,
            "category": category,
            "amount": amount,
            "date": day(ago),
            "status": "posted",
            **over,
        }
        return str(_ok(client.post("/transactions", json=body))["id"])

    # Checking has a bank feed, so its pending hand entry waits for the bank.
    with db.get_sessionmaker().begin() as session:
        connection = Connection(provider="simplefin", status="active")
        session.add(connection)
        session.flush()
        create_account(
            session,
            name="Checking",
            type_="checking",
            path=CHECKING,
            connection_id=connection.id,
            external_id="SYN-PIN-1",
            actor_token_id=None,
        )
    _ok(client.post("/accounts", json={"name": "Savings", "type": "savings", "path": SAVINGS}))
    for name, path in (("Food", FOOD), ("Home", HOME)):
        body = {"name": name, "type": "category_expense", "path": path}
        _ok(client.post("/categories", json=body))
    row("-4.25", 9, payee="Corner Coffee")
    row("12.10", 7, payee="Corner Coffee", memo="returned the mug")
    # Three on one day: the tie is broken by creation.
    row("-80.00", 5, HOME, status="pending")
    row("-1.00", 5)
    row("-2.50", 5, payee="Zebra Books")
    split = row("-100.00", 4, payee="Big Store")
    lines = [{"category": FOOD, "amount": "-10.00"}, {"category": HOME, "amount": "-90.00"}]
    _ok(client.put(f"/transactions/{split}/split", json={"lines": lines}))
    transfer = {
        "from_account": CHECKING,
        "to_account": SAVINGS,
        "amount": "250.00",
        "date": day(3),
        "status": "posted",
    }
    _ok(client.post("/transactions/transfer", json=transfer))
    for voided in (row("-500.00", 2), row("-700.00", 1, status="pending")):
        _ok(client.post(f"/transactions/{voided}/void", json={}))
    row("-33.33", -6, HOME, status="expected")
    return client


def _pinned(client: TestClient, params: dict[str, Any]) -> str:
    """The body as sent, each id, instant and cursor replaced by its first
    appearance."""
    response = client.get("/transactions", params=params)
    assert response.status_code == 200, response.text
    seen: dict[str, str] = {}
    accounts: dict[str, str] = {}

    def name(match: re.Match[str]) -> str:
        kind = match.lastgroup or "instant"
        if kind == "account":
            return accounts.setdefault(match[0], f"account-{len(accounts) + 1}")
        return seen.setdefault(match[0], f"{kind}-{len(seen) + 1}")

    return ID_OR_INSTANT.sub(name, response.text)


def test_the_default_answer_is_unchanged(ledger: TestClient) -> None:
    answers = {name: _pinned(ledger, params) for name, params in READS.items()}
    if REGENERATE:
        # Readable in a diff; compared below as the exact text of each body.
        written = {name: json.loads(body) for name, body in answers.items()}
        FIXTURE.write_text(json.dumps(written, indent=1, ensure_ascii=False) + "\n")
        pytest.skip(f"wrote {FIXTURE.name}; commit it")
    expected = json.loads(FIXTURE.read_text())
    assert list(expected) == list(READS)
    for name, body in answers.items():
        # First as data, for a readable failure; then the bytes: key order,
        # number spelling and spacing as the server writes them.
        assert json.loads(body) == expected[name], name
        assert body == json.dumps(expected[name], separators=(",", ":"), ensure_ascii=False), name


def test_the_ledger_holds_what_it_claims(ledger: TestClient) -> None:
    """Guards the fixture against a ledger that stopped covering a shape."""
    expected = json.loads(FIXTURE.read_text())
    rows = expected["every status"]["items"]
    assert {row["status"] for row in rows} >= {"pending", "posted", "expected", "void"}
    assert any(row["is_transfer"] for row in rows) and any(row["split_lines"] for row in rows)
    assert any(row["unmatched"] for row in rows)
    assert any(row["payee"] is None for row in rows) and any(row["balance"] for row in rows)
    dates = [row["date"] for row in rows]
    assert dates == sorted(dates, reverse=True) and len(set(dates)) < len(dates)
    assert all(answer["items"] for answer in expected.values())
