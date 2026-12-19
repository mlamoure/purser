"""A register page read without its count (#1434).

``GET /transactions?include_total=false`` skips counting every row the
filters select (on a 50,000-row account the count was most of the read):
``total`` is null and ``has_more`` says whether rows follow. The rows and
their order are the same as with the count, page by page. Synthetic data
only.
"""

from datetime import timedelta
from typing import Any

from fastapi.testclient import TestClient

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
