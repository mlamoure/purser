"""A converted payment still backs Checking after a rename (#1953)."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from tests.conftest import PinnedClock
from tests.test_transfer_pair_suggestions import _categorize_rule
from tests.test_transfers import Harness, _epoch, two_account_payload


def _sync(
    feed: Harness, connection: str, count: int, *, pending: bool = False, deposit: bool = False
) -> None:
    rows = [
        {"id": "start", "posted": _epoch(10), "amount": "2500.00", "description": "Deposit"},
        *[
            {
                "id": f"payment-{i}",
                "posted": _epoch(20 + i),
                "amount": "-75.00",
                "description": "Transfer to Savings",
            }
            for i in range(count)
        ],
    ]
    if pending:
        rows[1].update(posted=0, transacted_at=_epoch(20), pending=True)
    savings = [
        {"id": "receipt", "posted": _epoch(21), "amount": "75.00", "description": "Savings receipt"}
    ]
    payload = two_account_payload(rows, savings if deposit else [])
    payload["accounts"][1]["balance"] = "75.00" if deposit else "0.00"
    payload["accounts"][0]["balance"] = "2425.00" if count == 1 else "2350.00"
    feed.use_payload(payload)
    feed.sync(connection)
    assert feed.client.post("/matching/run").is_success


def _balances(client: TestClient) -> tuple[Decimal, Decimal]:
    accounts = client.get("/accounts", params={"include_balances": True}).json()
    balances = {
        a["path"]: Decimal(a["balance"])
        for a in accounts
        if a["path"] in ("assets.checking", "assets.savings")
    }
    return balances["assets.checking"], balances["assets.savings"]


@pytest.fixture
def converted(
    request: pytest.FixtureRequest,
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    pinned_clock: PinnedClock,
) -> tuple[Harness, str, str]:
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))
    feed = Harness(client, monkeypatch)
    feed.use_payload(two_account_payload([], []))
    connection = feed.connect_and_map_both()
    pending = getattr(request, "param", None) == "pending"
    _sync(feed, connection, 1, pending=pending)
    payment, _ = client.get("/transactions", params={"account": "assets.checking"}).json()["items"]
    change = client.patch(f"/transactions/{payment['id']}", json={"category": "[assets.savings]"})
    assert change.is_success, change.text
    transfer = change.json()["id"]
    if not pending:
        assert _balances(client) == (Decimal("2425.00"), Decimal("75.00"))
    return feed, connection, transfer


def _rename(client: TestClient, transfer: str) -> str:
    change = client.patch(f"/transactions/{transfer}", json={"payee": "Holiday fund"})
    assert change.is_success, change.text
    return str(change.json()["id"])


@pytest.mark.parametrize("edit", ["none", "payee", "payee-memo-date", "display-name"])
def test_second_payment_stays_separate(
    client: TestClient, converted: tuple[Harness, str, str], edit: str
) -> None:
    feed, connection, transfer = converted
    if edit == "display-name":
        [item] = client.get("/payees/manage", params={"q": "Transfer to Savings"}).json()
        change = client.patch(
            f"/payees/{item['id']}/display-name",
            json={"expected": item["payee"], "payee": "Holiday fund"},
        )
        assert change.is_success, change.text
    elif edit != "none":
        transfer = _rename(client, transfer)
        if edit == "payee-memo-date":
            memo = client.patch(f"/transactions/{transfer}", json={"memo": "June saving"})
            assert memo.is_success, memo.text
            # A converted bank payment cannot move to another date.
            date = client.patch(f"/transactions/{memo.json()['id']}", json={"date": "2026-06-21"})
            assert date.status_code == 422, date.text
            assert "convert it back to a category" in date.text
    _sync(feed, connection, 2)
    assert _balances(client) == (Decimal("2350.00"), Decimal("75.00"))
    rows = client.get("/transactions", params={"account": "assets.checking"}).json()["items"]
    assert len(rows) == 3


def test_renamed_transfer_still_refuses_void(
    client: TestClient, converted: tuple[Harness, str, str]
) -> None:
    _, _, transfer = converted
    renamed = _rename(client, transfer)
    void = client.post(f"/transactions/{renamed}/void")
    assert void.status_code == 422 and "a transfer is not voided" in void.text


def _registers(client: TestClient) -> tuple[Decimal, Decimal, int, int]:
    def count(account: str) -> int:
        return len(client.get("/transactions", params={"account": account}).json()["items"])

    return (*_balances(client), count("assets.checking"), count("assets.savings"))


@pytest.mark.parametrize("converted", ["pending"], indirect=True)
@pytest.mark.parametrize("bank_posts", [False, True])
def test_post_by_hand_then_rename(
    client: TestClient, converted: tuple[Harness, str, str], bank_posts: bool
) -> None:
    feed, connection, transfer = converted
    post = client.post(f"/transactions/{transfer}/post")
    assert post.is_success, post.text
    assert _balances(client) == (Decimal("2425.00"), Decimal("75.00"))
    _rename(client, transfer)
    if bank_posts:
        _sync(feed, connection, 1)
    assert _registers(client) == (Decimal("2425.00"), Decimal("75.00"), 2, 1)
    for _ in range(2):
        _sync(feed, connection, 2, pending=not bank_posts)
        assert _registers(client) == (Decimal("2350.00"), Decimal("75.00"), 3, 1)


@pytest.mark.parametrize(
    ("converted", "edit", "renames"),
    [
        ("posted", "none", 0),
        ("posted", "transfer", 1),
        ("posted", "transfer", 3),
        ("posted", "deposit", 0),
        ("posted", "rule", 0),
        ("pending", "bank-posts", 0),
    ],
    indirect=["converted"],
)
def test_unlinked_deposit_stays_separate(
    client: TestClient, converted: tuple[Harness, str, str], edit: str, renames: int
) -> None:
    feed, connection, transfer = converted
    _sync(feed, connection, 1, pending=edit == "bank-posts", deposit=True)
    assert _registers(client) == (Decimal("2425.00"), Decimal("75.00"), 2, 1)
    unlink = client.post(f"/transactions/{transfer}/unlink-transfer")
    assert unlink.is_success, unlink.text
    separate = (Decimal("2425.00"), Decimal("150.00"), 2, 2)
    assert _registers(client) == separate
    if edit == "deposit":
        rows = client.get("/transactions", params={"account": "assets.savings"}).json()["items"]
        _rename(client, next(row["id"] for row in rows if not row["is_transfer"]))
    elif edit == "rule":
        category = client.post(
            "/categories",
            json={"name": "Dining", "type": "category_expense", "path": "expenses.dining"},
        )
        assert category.is_success, category.text
        _categorize_rule(client, "Savings receipt", "expenses.dining")
    for i in range(renames):
        change = client.patch(f"/transactions/{transfer}", json={"payee": f"Fund {i}"})
        assert change.is_success, change.text
        transfer = change.json()["id"]
    for _ in range(2):
        _sync(feed, connection, 1, deposit=True)
        assert _registers(client) == separate
    if edit == "rule":
        rows = client.get("/transactions", params={"account": "assets.savings"}).json()["items"]
        assert any(row["category_path"] == "expenses.dining" for row in rows)
