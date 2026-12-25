"""Favorite accounts (#1580, decision 428, DESIGN §3.4).

``favorite`` on ``PATCH /accounts/{id}`` sets and clears ``favorite_at`` the
way ``hidden`` does ``hidden_at``: write scope, one audit row, no event, real
accounts only. It changes nothing else: the listing keeps its order (the apps
put favorites first). The MCP side lives in tests/test_mcp.py.
"""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from purser.models import Account, AuditLog, Event


@pytest.fixture
def seeded(admin_client: TestClient) -> dict[str, str]:
    """Two checking accounts, the second one last by path, and a category."""

    def make(endpoint: str, name: str, type_: str, path: str) -> str:
        resp = admin_client.post(endpoint, json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
        return str(resp.json()["id"])

    return {
        "first": make("/accounts", "Everyday", "checking", "assets.a_checking"),
        "last": make("/accounts", "Bills", "checking", "assets.b_checking"),
        "category": make("/categories", "Groceries", "category_expense", "expenses"),
    }


def _patch(client: TestClient, account_id: str, favorite: bool) -> dict[str, object]:
    resp = client.patch(f"/accounts/{account_id}", json={"favorite": favorite})
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def test_a_favorite_is_set_kept_and_cleared(
    seeded: dict[str, str], admin_client: TestClient, db_session: Session
) -> None:
    events = db_session.execute(select(func.count()).select_from(Event)).scalar_one()
    listing = [a["id"] for a in admin_client.get("/accounts").json()]
    assert all(a["favorite_at"] is None for a in admin_client.get("/accounts").json())

    set_at = _patch(admin_client, seeded["last"], True)["favorite_at"]
    assert set_at is not None
    # Again: still the first time it was made one.
    assert _patch(admin_client, seeded["last"], True)["favorite_at"] == set_at
    # Another field leaves it alone.
    renamed = admin_client.patch(f"/accounts/{seeded['last']}", json={"name": "Bills account"})
    assert renamed.json()["favorite_at"] == set_at
    assert admin_client.get(f"/accounts/{seeded['last']}").json()["favorite_at"] == set_at
    after = admin_client.get("/accounts").json()
    assert {a["id"]: a["favorite_at"] for a in after} == {
        seeded["first"]: None,
        seeded["last"]: set_at,
    }
    # The API's order is not the favorites'.
    assert [a["id"] for a in after] == listing

    assert _patch(admin_client, seeded["last"], False)["favorite_at"] is None
    assert _patch(admin_client, seeded["last"], False)["favorite_at"] is None
    assert db_session.execute(select(func.count()).select_from(Event)).scalar_one() == events


def test_each_change_is_audited(
    seeded: dict[str, str], admin_client: TestClient, db_session: Session
) -> None:
    set_at = _patch(admin_client, seeded["first"], True)["favorite_at"]
    _patch(admin_client, seeded["first"], False)
    rows = db_session.execute(
        select(AuditLog)
        .where(
            AuditLog.action == "account.update",
            AuditLog.entity_id == uuid.UUID(seeded["first"]),
        )
        .order_by(AuditLog.seq)
    ).scalars()
    changes = [
        (r.before_after["before"]["favorite_at"], r.before_after["after"]["favorite_at"])
        for r in rows
    ]
    assert len(changes) == 2 and set_at is not None
    assert changes[0][0] is None and changes[0][1] is not None
    assert changes[1] == (changes[0][1], None)


def test_a_hidden_and_a_closed_account_may_be_favorites(
    seeded: dict[str, str], admin_client: TestClient
) -> None:
    assert (
        admin_client.patch(f"/accounts/{seeded['first']}", json={"hidden": True}).status_code == 200
    )
    assert admin_client.post(f"/accounts/{seeded['last']}/close", json={}).status_code == 200
    assert _patch(admin_client, seeded["first"], True)["hidden_at"] is not None
    assert _patch(admin_client, seeded["last"], True)["closed_at"] is not None


def test_a_read_token_reads_it_and_cannot_set_it(
    seeded: dict[str, str], admin_client: TestClient, client: TestClient
) -> None:
    _patch(admin_client, seeded["first"], True)
    tokens = {
        scope: admin_client.post(
            "/tokens", json={"name": f"favorite-{scope}", "scopes": scopes}
        ).json()["token"]
        for scope, scopes in (("read", ["read"]), ("write", ["read", "write"]))
    }
    client.cookies.clear()
    url = f"/accounts/{seeded['first']}"
    read = {"Authorization": f"Bearer {tokens['read']}"}
    assert client.get(url, headers=read).json()["favorite_at"] is not None
    assert client.patch(url, json={"favorite": False}, headers=read).status_code == 403
    assert client.get(url, headers=read).json()["favorite_at"] is not None
    write = {"Authorization": f"Bearer {tokens['write']}"}
    cleared = client.patch(url, json={"favorite": False}, headers=write)
    assert cleared.status_code == 200 and cleared.json()["favorite_at"] is None


def test_a_category_is_never_a_favorite(
    seeded: dict[str, str], admin_client: TestClient, db_session: Session
) -> None:
    resp = admin_client.patch(f"/accounts/{seeded['category']}", json={"favorite": True})
    assert resp.status_code == 422
    assert "PATCH /categories" in resp.json()["detail"]
    category = db_session.get(Account, uuid.UUID(seeded["category"]))
    assert category is not None
    category.favorite_at = func.now()  # type: ignore[assignment]
    with pytest.raises(IntegrityError, match="accounts_virtual_favorite_null"):
        db_session.flush()
    db_session.rollback()
