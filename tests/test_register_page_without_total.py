"""A register page read without its count (#1434).

``GET /transactions?include_total=false`` skips counting every row the
filters select (on a 50,000-row account the count was most of the read):
``total`` is null and ``has_more`` says whether rows follow. The rows and
their order are the same as with the count, page by page. ``after`` takes a
page's ``next_cursor`` and reads the rows that follow it, the same rows an
offset reads. Synthetic data only.
"""

import uuid
from collections.abc import Collection
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from purser import db, ledger, lineage
from purser.core import ledger as core
from tests.conftest import today

ACCOUNT = "assets.paged_checking"


def _page(client: TestClient, **params: Any) -> dict[str, Any]:
    response = client.get("/transactions", params={"account": ACCOUNT, **params})
    assert response.status_code == 200, response.text
    return dict(response.json())


def test_pages_without_the_count_are_the_same_rows(admin_client: TestClient) -> None:
    response = admin_client.post(
        "/accounts", json={"name": "Paged", "type": "checking", "path": ACCOUNT}
    )
    assert response.status_code == 201, response.text
    response = admin_client.post(
        "/categories",
        json={"name": "Groceries", "type": "category_expense", "path": "expenses.groceries"},
    )
    assert response.status_code == 201, response.text
    for i in range(23):
        response = admin_client.post(
            "/transactions",
            json={
                "account": ACCOUNT,
                "category": "expenses.groceries",
                "amount": f"-{i + 1}.00",
                "date": (today() - timedelta(days=i % 5)).isoformat(),
                "status": "posted",
            },
        )
        assert response.status_code == 201, response.text
    for statuses in (["pending", "posted"], ["pending", "posted", "unmatched"]):
        counted = _page(admin_client, status=statuses, limit=200)
        assert counted["total"] == 23 and counted["has_more"] is False
        seen: list[str] = []
        offset = 0
        while True:
            page = _page(
                admin_client, status=statuses, limit=10, offset=offset, include_total=False
            )
            assert page["total"] is None
            seen += [row["id"] for row in page["items"]]
            with_count = _page(admin_client, status=statuses, limit=10, offset=offset)
            assert page["items"] == with_count["items"]
            assert page["has_more"] is with_count["has_more"]
            if not page["has_more"]:
                break
            offset += 10
        assert seen == [row["id"] for row in counted["items"]]
    assert _page(admin_client, limit=23, include_total=False)["has_more"] is False
    assert _page(admin_client, limit=22, include_total=False)["has_more"] is True


def _post(client: TestClient, path: str, body: dict[str, Any]) -> dict[str, Any]:
    response = client.post(path, json=body)
    assert response.status_code == 201, response.text
    return dict(response.json())


def _walk(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    """Every row of a read, page by page after ``next_cursor``."""
    seen: list[dict[str, Any]] = []
    page = _page(client, **params)
    while True:
        seen += page["items"]
        assert page["has_more"] is (page["next_cursor"] is not None)
        if not page["has_more"]:
            return seen
        page = _page(client, **params, after=page["next_cursor"])
        assert page["total"] is None, "the count belongs to the first page"
        assert page["items"], "has_more promised rows"


@pytest.fixture
def paged(admin_client: TestClient) -> TestClient:
    _post(admin_client, "/accounts", {"name": "Paged", "type": "checking", "path": ACCOUNT})
    _post(
        admin_client,
        "/categories",
        {"name": "Groceries", "type": "category_expense", "path": "expenses.groceries"},
    )
    for i in range(23):
        _post(
            admin_client,
            "/transactions",
            {
                "account": ACCOUNT,
                "category": "expenses.groceries",
                "amount": f"-{i + 1}.00",
                "date": (today() - timedelta(days=i % 5)).isoformat(),
                "status": "pending" if i % 7 == 0 else "posted",
                "payee": "Corner Shop" if i % 3 else "Book Store",
            },
        )
    # Rows one database transaction wrote share created_at: id orders them.
    with db.get_sessionmaker()() as session:
        for i in range(7):
            ledger.create_flat_transaction(
                session,
                account_ref=ACCOUNT,
                category_ref="expenses.groceries",
                amount=Decimal(-100 - i),
                date=today() - timedelta(days=i % 2),
                requested_status=core.Status.POSTED,
                payee_name="Corner Shop" if i % 2 else "Book Store",
                token=None,
            )
        session.commit()
    return admin_client


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"status": ["pending", "posted", "unmatched"], "include_total": False},
        {"status": ["posted"]},
        {"status": ["unmatched"]},
        {"start": "2000-01-01", "category": "expenses.groceries"},
        {"q": "corner"},
        {"q": "corner", "include_total": False},
        {"q": "-corner"},
        {"q": "amount:>10"},
    ],
)
def test_the_cursor_walks_the_rows_the_offset_does(
    paged: TestClient, params: dict[str, Any]
) -> None:
    whole = _page(paged, **params, limit=200)["items"]
    for limit in (1, 4, 10, 23):
        assert _walk(paged, **params, limit=limit) == whole


def test_a_row_added_above_the_cursor_is_not_seen_and_moves_nothing(paged: TestClient) -> None:
    first = _page(paged, limit=10)
    rest = _page(paged, limit=200, offset=10)["items"]
    _post(
        paged,
        "/transactions",
        {
            "account": ACCOUNT,
            "category": "expenses.groceries",
            "amount": "-99.00",
            "date": today().isoformat(),
            "status": "posted",
        },
    )
    after = _page(paged, limit=200, after=first["next_cursor"])
    assert [row["id"] for row in after["items"]] == [row["id"] for row in rest]
    # An offset counts from the cursor.
    skipped = _page(paged, limit=5, offset=3, after=first["next_cursor"])
    assert [row["id"] for row in skipped["items"]] == [row["id"] for row in rest[3:8]]


@pytest.mark.parametrize("cursor", ["", "nonsense", "MjAyNi0wMS0wMg", "é", "A" * 500])
def test_a_cursor_no_page_gave_is_refused(paged: TestClient, cursor: str) -> None:
    response = paged.get("/transactions", params={"account": ACCOUNT, "after": cursor})
    assert response.status_code == 422, response.text


def test_a_page_reads_each_correction_step_once(
    paged: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However many of the page's parts walk the correction chains, and the
    next request reads them again."""
    rows = _page(paged, status=["posted"], limit=200)["items"]
    for amount in ("-41.00", "-42.00", "-43.00"):
        head = next(r for r in _page(paged, limit=200)["items"] if r["id"] == rows[0]["id"])
        response = paged.patch(f"/transactions/{head['id']}", json={"amount": amount})
        assert response.status_code == 200, response.text
        rows[0]["id"] = response.json()["id"]
    asked: list[uuid.UUID] = []
    read = lineage._read_corrections

    def counted(session: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
        asked.extend(ids)
        return read(session, ids)

    monkeypatch.setattr(lineage, "_read_corrections", counted)
    first = _page(paged, limit=200)
    assert len(asked) == len(set(asked)) >= len(first["items"])
    once = sorted(asked)
    asked.clear()
    assert _page(paged, limit=200) == first
    assert sorted(asked) == once
