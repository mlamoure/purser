"""`AccountOut.feed_provider`: where an account's transactions come from
(issue #1186 G). The provider of the account's bank connection, null for an
account with no bank feed; the register header reads it. A brokerage
account's holdings source is `holdings_source`, a separate setting.

Synthetic data only.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

import purser.db
from purser.models import Account, Connection

CHECKING, CARD, BROKERAGE, CASH = (
    "assets.checking",
    "liabilities.card",
    "assets.brokerage",
    "assets.cash",
)


def _ok(resp: Any) -> Any:
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


@pytest.fixture
def seeded(admin_client: TestClient) -> dict[str, str]:
    """Everyday on a SimpleFIN connection, the card and the brokerage on a
    Plaid one, the wallet on none. Account ids by path."""
    ids = {}
    for name, type_, path in (
        ("Everyday", "checking", CHECKING),
        ("Rewards Card", "credit_card", CARD),
        ("Example Brokerage", "brokerage", BROKERAGE),
        ("Wallet", "cash", CASH),
    ):
        made = _ok(admin_client.post("/accounts", json={"name": name, "type": type_, "path": path}))
        assert made["feed_provider"] is None  # a new account has no feed
        ids[path] = made["id"]
    with purser.db.get_sessionmaker().begin() as session:
        for provider, paths in (("simplefin", [CHECKING]), ("plaid", [CARD, BROKERAGE])):
            connection = Connection(provider=provider)
            session.add(connection)
            session.flush()
            for path in paths:
                account = session.execute(select(Account).where(Account.path == path)).scalar_one()
                account.connection_id = connection.id
    return ids


def test_the_list_names_each_accounts_provider(seeded: dict[str, str], client: TestClient) -> None:
    listed = {a["path"]: a for a in _ok(client.get("/accounts"))}
    assert {path: a["feed_provider"] for path, a in listed.items()} == {
        CHECKING: "simplefin",
        CARD: "plaid",
        BROKERAGE: "plaid",
        CASH: None,
    }
    # The holdings source is its own setting, whatever the transactions' is.
    assert listed[BROKERAGE]["holdings_source"] == "feed"
    with_balances = _ok(client.get("/accounts", params={"include_balances": True}))
    assert {a["path"]: a["feed_provider"] for a in with_balances} == {
        CHECKING: "simplefin",
        CARD: "plaid",
        BROKERAGE: "plaid",
        CASH: None,
    }


def test_the_detail_names_the_provider(seeded: dict[str, str], client: TestClient) -> None:
    assert _ok(client.get(f"/accounts/{seeded[CHECKING]}"))["feed_provider"] == "simplefin"
    assert _ok(client.get(f"/accounts/{seeded[CARD]}"))["feed_provider"] == "plaid"
    assert _ok(client.get(f"/accounts/{seeded[CASH]}"))["feed_provider"] is None
    renamed = _ok(client.patch(f"/accounts/{seeded[CARD]}", json={"name": "Travel Card"}))
    assert renamed["feed_provider"] == "plaid"


def test_an_api_token_reads_the_provider_but_no_connection_id(
    seeded: dict[str, str], client: TestClient
) -> None:
    token = _ok(client.post("/tokens", json={"name": "my-agent", "scopes": ["read"]}))["token"]
    listed = _ok(client.get("/accounts", headers={"Authorization": f"Bearer {token}"}))
    by_path = {a["path"]: a for a in listed}
    assert by_path[CHECKING]["feed_provider"] == "simplefin"
    assert by_path[CHECKING]["connection_id"] is None
    assert by_path[CASH]["feed_provider"] is None


def test_the_list_reads_the_connections_once(seeded: dict[str, str], client: TestClient) -> None:
    """One query for the listed accounts' connections, however many there
    are: no query per account."""
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if "FROM connections" in statement:
            statements.append(statement)

    engine = purser.db.get_engine()
    event.listen(engine, "before_cursor_execute", record)
    try:
        assert len(_ok(client.get("/accounts"))) == 4
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(statements) == 1
