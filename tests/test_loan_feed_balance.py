"""Record balance includes pending payments with or without a feed (#1978)."""

from decimal import Decimal

import pytest

from tests.conftest import today
from tests.test_feed import FeedHarness, _map_typed
from tests.test_feed import feed_env as feed_env
from tests.test_feed import harness as harness
from tests.test_loan_ledger import LOAN, _balance, _loan_payload, _rows
from tests.test_loan_manual_payment import HOUSE, _account, _category, _enter, _reports


@pytest.mark.parametrize(
    "kind,path,opening,reported,statement",
    [
        ("loan", LOAN, "-1000.00", "-900.00", "900.00"),
        ("property", HOUSE, "1000.00", "1100.00", "1100.00"),
    ],
)
@pytest.mark.parametrize("connected", [True, False])
def test_record_balance_counts_pending_payments(
    harness: FeedHarness,
    kind: str,
    path: str,
    opening: str,
    reported: str,
    statement: str,
    connected: bool,
) -> None:
    client = harness.client
    if connected:
        harness.use_payload(_loan_payload(opening))
        connection = harness.connect()
        _map_typed(harness, connection, "LOAN-1", path, kind)
        harness.sync(connection)
    else:
        created = client.post("/accounts", json={"name": kind, "type": kind, "path": path})
        assert created.status_code == 201, created.text
        change = client.post(
            f"/accounts/{created.json()['id']}/value-changes",
            json={"as_of": today().isoformat(), "amount": opening},
        )
        assert change.status_code in (200, 201), change.text
    _category(harness)
    assert _enter(harness, path, status="pending")["status"] == "pending"
    if connected:
        _reports(harness, connection, reported)
    assert _balance(client, path) == Decimal(reported)
    account = _account(harness, path)["id"]
    results = []
    for dry_run in (True, False):
        response = client.post(
            f"/accounts/{account}/reconcile",
            json={
                "as_of": today().isoformat(),
                "basis": "posted",
                "statement_balance": statement,
                "dry_run": dry_run,
            },
        )
        assert response.status_code in (200, 201), response.text
        results.append(response.json())
    assert (_balance(client, path), len(_rows(client, path))) == (Decimal(reported), 2)
    if connected:
        _reports(harness, connection, reported)
        assert (_balance(client, path), len(_rows(client, path))) == (Decimal(reported), 2)
    for result in results:
        assert Decimal(result["ledger_balance"]) == Decimal(reported)
        assert Decimal(result["adjustment"]) == Decimal("0.00")
        assert Decimal(result["balance_today"]) == Decimal(reported)
