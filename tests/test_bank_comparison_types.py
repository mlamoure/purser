"""The account page compares loans and investment accounts with the bank (#1456).

A loan's register is set against the lender's balance exactly as a checking
account's is. An investment account's cash plus its holdings, valued at the
market values the fetch itself reported, is set against the broker's balance,
so a price that moved since the fetch makes no difference while wrong cash or
wrong positions do. A feed that sends no currency is in the account's.
Synthetic data only.
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser import crypto, db, ledger
from purser.core import ledger as core
from purser.models import Account, Connection, HoldingsSnapshot, RawFetch
from tests import test_loan_ledger as loan_ledger
from tests.conftest import today
from tests.test_feed import FeedHarness
from tests.test_feed import feed_env as feed_env
from tests.test_feed import harness as harness

LOAN = "liabilities.snapshot_loan"
BROKER = "assets.snapshot_broker"
EXTERNAL = "BANK-SYNTHETIC-1111"
BANK_AT = datetime(2026, 9, 10, 15, 42, 31, tzinfo=UTC)


def _bank(**changes: Any) -> dict[str, Any]:
    return {
        "id": EXTERNAL,
        "name": "Synthetic account 1111",
        "balance": "100.00",
        "currency": "USD",
        "balance-date": int(BANK_AT.timestamp()),
        **changes,
    }


def _archive(connection_id: uuid.UUID, account: dict[str, Any]) -> None:
    with db.get_sessionmaker().begin() as session:
        session.add(
            RawFetch(
                connection_id=connection_id,
                content_hash=uuid.uuid4().hex,
                payload_enc=crypto.encrypt_json({"accounts": [account]}),
            )
        )


def _account(type_: str, path: str) -> uuid.UUID:
    with db.get_sessionmaker().begin() as session:
        connection = Connection(provider="simplefin", status="active")
        session.add(connection)
        session.flush()
        account = ledger.create_account(
            session,
            name="Synthetic",
            type_=type_,
            path=path,
            connection_id=connection.id,
            external_id=EXTERNAL,
            actor_token_id=None,
        )
        if type_ == "brokerage":
            account.investment_kind = account.investment_group = "brokerage"
            account.tax_treatment = "taxable"
        ledger.create_account(
            session,
            name="Groceries",
            type_="category_expense",
            path="expenses.groceries",
            actor_token_id=None,
        )
        return account.id


def _connection(account_id: uuid.UUID) -> uuid.UUID:
    with db.get_sessionmaker()() as session:
        account = session.get(Account, account_id)
        assert account is not None and account.connection_id is not None
        return account.connection_id


def _entry(path: str, amount: str) -> None:
    with db.get_sessionmaker().begin() as session:
        ledger.create_flat_transaction(
            session,
            account_ref=path,
            category_ref="expenses.groceries",
            amount=Decimal(amount),
            date=today(),
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
            content_hash=uuid.uuid4().hex,
            source_fetch_id=None,
        )


def _holding(account_id: uuid.UUID, symbol: str, shares: str, value: str) -> None:
    with db.get_sessionmaker().begin() as session:
        account = session.get(Account, account_id)
        assert account is not None
        session.add(
            HoldingsSnapshot(
                account_id=account_id,
                as_of=today(),
                symbol=symbol,
                quantity=Decimal(shares),
                market_value=Decimal(value),
                source=account.holdings_source,
            )
        )


def _fetched(symbol: str, shares: str, value: str) -> dict[str, str]:
    return {"id": f"H-{symbol}", "symbol": symbol, "shares": shares, "market_value": value}


def _snapshot(client: TestClient, account_id: uuid.UUID) -> dict[str, Any]:
    response = client.get(f"/accounts/{account_id}")
    assert response.status_code == 200, response.text
    return dict(response.json()["bank_snapshot"])


@pytest.mark.parametrize("reported,difference", [("-1000.00", "0"), ("-950.00", "-50")])
def test_loan_compares_with_the_lender(
    admin_client: TestClient, reported: str, difference: str
) -> None:
    loan = _account("loan", LOAN)
    _archive(_connection(loan), _bank(balance=reported))
    _entry(LOAN, "-1000")
    result = _snapshot(admin_client, loan)
    assert result["comparison_unavailable"] is None
    comparison = result["comparison"]
    assert Decimal(comparison["purser_balance"]) == Decimal("-1000")
    assert Decimal(comparison["difference"]) == Decimal(difference)
    assert comparison["holdings_value"] is None and comparison["cash_balance"] is None


def test_a_loan_after_a_sync_shows_what_the_lender_has_not(harness: FeedHarness) -> None:
    """A hand payment shows as the difference until the next sync; the sync's
    row brings the register to the lender (decision 190), so the comparison
    is the same again, and the loan's register carries no clearing marks."""
    client = harness.client
    connection = loan_ledger._connect_loan(harness, "-200000.00")
    loan_id = next(a["id"] for a in client.get("/accounts").json() if a["path"] == loan_ledger.LOAN)
    loan_ledger._checking(client)
    loan_ledger._pay(client, "1200.00")
    before = client.get(f"/accounts/{loan_id}").json()["bank_snapshot"]["comparison"]
    assert Decimal(before["difference"]) == Decimal("1200")
    assert before["not_cleared_count"] == 0
    assert Decimal(before["unexplained_difference"]) == Decimal("1200")

    harness.sync(connection)  # the lender still says -200,000.00
    after = client.get(f"/accounts/{loan_id}").json()["bank_snapshot"]["comparison"]
    assert Decimal(after["purser_balance"]) == Decimal("-200000.00")
    assert Decimal(after["difference"]) == 0
    assert after["not_cleared_count"] == 0
    assert Decimal(after["not_cleared_total"]) == 0
    assert Decimal(after["unexplained_difference"]) == 0
    rows = client.get("/transactions", params={"account": loan_ledger.LOAN}).json()["items"]
    assert rows and all(row["clearing_status"] is None for row in rows)
    unmatched = client.get(
        "/transactions", params={"account": loan_ledger.LOAN, "status": "unmatched"}
    ).json()["items"]
    assert unmatched == []


@pytest.mark.parametrize(
    "cash,stored,difference",
    [
        # Purser values the fund at a newer price; the fetch's own value applies.
        ("500", "1200.00", "0"),
        ("500", "1000.00", "0"),
        # Cash the broker does not hold.
        ("600", "1200.00", "100"),
    ],
)
def test_investment_compares_cash_plus_holdings_at_the_fetch_values(
    admin_client: TestClient, cash: str, stored: str, difference: str
) -> None:
    broker = _account("brokerage", BROKER)
    _holding(broker, "FUND", "10", stored)
    _archive(
        _connection(broker),
        _bank(balance="1500.00", currency=None, holdings=[_fetched("FUND", "10", "1000.00")]),
    )
    _entry(BROKER, cash)
    result = _snapshot(admin_client, broker)
    assert result["currency"] is None and result["comparison_unavailable"] is None
    comparison = result["comparison"]
    assert Decimal(comparison["holdings_value"]) == Decimal("1000")
    assert Decimal(comparison["cash_balance"]) == Decimal(cash)
    assert Decimal(comparison["purser_balance"]) == Decimal(cash) + 1000
    assert Decimal(comparison["difference"]) == Decimal(difference)


@pytest.mark.parametrize("sent", ["0.00", "0", None])
def test_a_holding_the_fetch_lists_at_zero_keeps_purser_s_value(
    admin_client: TestClient, sent: str | None
) -> None:
    """A fund the feed lists with no value (or a zero one) is unpriced, as
    every reader treats it (decision 92): Purser values it from a stored
    close, and so does the comparison (#1480, decision 409)."""
    from purser.holdings import prices

    broker = _account("brokerage", BROKER)
    _holding(broker, "FUND", "10", "1000.00")
    _holding(broker, "PLAN", "4", "0")  # as the importer stores a zero value
    with db.get_sessionmaker().begin() as session:
        prices.record_price(
            session, symbol="PLAN", price_date=today(), close=Decimal("25.00"), token=None
        )
    plan = {"id": "H-PLAN", "symbol": "PLAN", "shares": "4"}
    if sent is not None:
        plan["market_value"] = sent
    _archive(
        _connection(broker),
        _bank(balance="1600.00", holdings=[_fetched("FUND", "10", "1000.00"), plan]),
    )
    _entry(BROKER, "500")
    comparison = _snapshot(admin_client, broker)["comparison"]
    assert Decimal(comparison["holdings_value"]) == Decimal("1100")
    assert Decimal(comparison["difference"]) == 0


def test_investment_positions_that_differ_show_as_a_difference(
    admin_client: TestClient,
) -> None:
    broker = _account("brokerage", BROKER)
    # Purser's set (an earlier fetch's) holds 12 shares and an OTHER; this
    # fetch holds 10 at 100 a share and no OTHER.
    _holding(broker, "FUND", "12", "1260.00")
    _holding(broker, "OTHER", "1", "40.00")
    _archive(
        _connection(broker),
        _bank(balance="1500.00", holdings=[_fetched("FUND", "10", "1000.00")]),
    )
    _entry(BROKER, "500")
    comparison = _snapshot(admin_client, broker)["comparison"]
    assert Decimal(comparison["holdings_value"]) == Decimal("1240")
    assert Decimal(comparison["difference"]) == Decimal("240")


def test_investment_without_fetched_holdings_is_not_compared(admin_client: TestClient) -> None:
    broker = _account("brokerage", BROKER)
    _holding(broker, "FUND", "10", "1000.00")
    _archive(_connection(broker), _bank(balance="1500.00"))
    result = _snapshot(admin_client, broker)
    assert result["comparison"] is None and result["register_balance"] is None
    assert result["comparison_unavailable"] == "no_holdings"


def test_a_feed_with_no_currency_is_in_the_account_currency(admin_client: TestClient) -> None:
    loan = _account("loan", LOAN)
    _archive(_connection(loan), _bank(balance="-1000.00", currency=None))
    _entry(LOAN, "-1000")
    result = _snapshot(admin_client, loan)
    assert result["currency"] is None
    assert Decimal(result["comparison"]["difference"]) == 0
