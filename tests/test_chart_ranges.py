"""Chart ranges follow the history the ledger holds (#1208).

GET /networth/history samples net worth on the chart ladder, so `all`
reaches the first day of history at any depth, and lists the named windows
the history covers; /accounts/{id}/balance/history lists them per account.
A window the history does not cover answers as `all`.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from purser import networth
from tests.conftest import PinnedClock, today


def test_offered_ranges_follow_the_first_day_of_history() -> None:
    end = date(2026, 6, 15)
    assert networth.offered_ranges(None, end) == []
    assert networth.offered_ranges(end, end) == []
    # Six weeks: a month, and all.
    assert networth.offered_ranges(end - timedelta(days=42), end) == ["1m", "all"]
    # Since before January 1 (177 days): the year to date too, not 6 months.
    assert networth.offered_ranges(date(2025, 12, 20), end) == ["1m", "3m", "ytd", "all"]
    # Twenty-three years: every window.
    assert networth.offered_ranges(date(2003, 4, 1), end) == list(networth.CHART_RANGES)
    # A window is offered only when history begins BEFORE its first day.
    year_ago = end - timedelta(days=365)
    assert "1y" not in networth.offered_ranges(year_ago, end)
    assert "1y" in networth.offered_ranges(year_ago - timedelta(days=1), end)
    # On January 1 the year to date is one day: not offered.
    assert "ytd" not in networth.offered_ranges(date(2020, 1, 1), date(2026, 1, 1))


@pytest.fixture
def checking(admin_client: TestClient) -> str:
    resp = admin_client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    )
    assert resp.status_code == 201, resp.text
    account_id: str = resp.json()["id"]
    resp = admin_client.post(
        "/categories",
        json={"name": "Salary", "type": "category_income", "path": "income.salary"},
    )
    assert resp.status_code == 201, resp.text
    return account_id


def _income(client: TestClient, amount: str, on: date) -> None:
    resp = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "income.salary",
            "amount": amount,
            "date": on.isoformat(),
            "status": "posted",
        },
    )
    assert resp.status_code == 201, resp.text


def _history(client: TestClient, **params: object) -> dict:
    resp = client.get("/networth/history", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_no_history_offers_nothing(admin_client: TestClient) -> None:
    body = _history(admin_client)
    assert body["history_start"] is None
    assert body["ranges"] == []
    assert body["range"] == "all"
    assert len(body["points"]) == 1
    assert body["change_pct"] is None


def test_a_short_history_opens_at_all_and_offers_only_what_it_covers(
    checking: str, client: TestClient
) -> None:
    first = today() - timedelta(days=40)
    _income(client, "100.00", first)
    _income(client, "50.00", today() - timedelta(days=2))

    body = _history(client)
    assert body["history_start"] == first.isoformat()
    assert "1m" in body["ranges"] and body["ranges"][-1] == "all"
    assert not {"3m", "6m", "1y", "5y", "10y"} & set(body["ranges"])
    # 1Y is not covered: the default is all, from the first day of history.
    assert body["range"] == "all"
    assert body["start"] == first.isoformat()
    assert body["points"][0]["date"] == first.isoformat()
    assert Decimal(body["points"][0]["net_worth"]) == Decimal("100.00")
    assert Decimal(body["current"]) == Decimal("150.00")
    assert Decimal(body["change"]) == Decimal("50.00")
    assert Decimal(body["change_pct"]) == Decimal("50.00")

    # A window the history does not cover answers as all.
    assert _history(client, range="5y")["range"] == "all"
    month = _history(client, range="1m")
    assert month["range"] == "1m"
    assert month["start"] == (today() - timedelta(days=30)).isoformat()
    assert month["interval_days"] == 1


@pytest.mark.parametrize("january_day", [1, 2])
def test_all_reaches_past_ten_years_within_the_point_cap(
    checking: str, client: TestClient, pinned_clock: PinnedClock, january_day: int
) -> None:
    pinned_clock.set(datetime(2027, 1, january_day, 12, tzinfo=UTC))
    first = today() - timedelta(days=23 * 365)
    _income(client, "1000.00", first)
    _income(client, "250.00", today() - timedelta(days=4000))
    _income(client, "250.00", today() - timedelta(days=10))

    body = _history(client)
    # Every window, except that the year to date is empty on January 1.
    assert body["ranges"] == [r for r in networth.CHART_RANGES if r != "ytd" or january_day > 1]
    assert body["range"] == "1y"  # the default when a year is covered
    assert body["interval_days"] == 1

    every = _history(client, range="all")
    assert every["start"] == first.isoformat()
    assert every["points"][0]["date"] == first.isoformat()
    assert every["points"][-1]["date"] == today().isoformat()
    assert len(every["points"]) <= networth.CHART_MAX_POINTS + 1
    assert Decimal(every["change"]) == Decimal("500.00")

    decade = _history(client, range="10y")
    assert decade["start"] == (today() - timedelta(days=3652)).isoformat()
    assert Decimal(decade["points"][0]["net_worth"]) == Decimal("1250.00")


def test_a_holdings_snapshot_starts_history(admin_client: TestClient, db_session: Session) -> None:
    from purser.models import HoldingsSnapshot

    resp = admin_client.post(
        "/accounts", json={"name": "Brokerage", "type": "brokerage", "path": "assets.brokerage"}
    )
    assert resp.status_code == 201, resp.text
    first = today() - timedelta(days=200)
    db_session.add(
        HoldingsSnapshot(
            account_id=uuid.UUID(resp.json()["id"]),
            as_of=first,
            symbol="VTI",
            quantity=Decimal("1"),
            cost_basis=Decimal("100.00"),
            market_value=Decimal("100.00"),
        )
    )
    db_session.commit()
    body = _history(admin_client)
    assert body["history_start"] == first.isoformat()
    assert "6m" in body["ranges"] and "1y" not in body["ranges"]


def test_an_accounts_history_lists_its_own_ranges(checking: str, client: TestClient) -> None:
    first = today() - timedelta(days=100)
    _income(client, "10.00", first)
    resp = client.get(f"/accounts/{checking}/balance/history", params={"range": "10y"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["first_activity"] == first.isoformat()
    assert "3m" in body["ranges"] and "6m" not in body["ranges"]
    assert body["range"] == "all"  # 10Y is not covered
    assert body["start"] == first.isoformat()
    assert (
        client.get(f"/accounts/{checking}/balance/history", params={"range": "3m"}).json()["range"]
        == "3m"
    )
