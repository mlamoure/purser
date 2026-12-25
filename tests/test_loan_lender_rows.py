"""A loan's register lands on its lender's figure whatever rows the lender
uses to describe a payment (#1451, decision 190). Synthetic data only."""

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from tests.conftest import today
from tests.test_feed import FeedHarness, _map_typed
from tests.test_feed import feed_env as feed_env
from tests.test_feed import harness as harness
from tests.test_loan_ledger import (
    CHECKING,
    LOAN,
    NOTE,
    TwoAccounts,
    _balance,
    _lender_row,
    _rows,
)

ADJUSTMENTS = "expenses.reconciliation_adjustments"
START = "-200000.00"
AFTER = "-199100.00"  # 900.00 of principal (700.00 regular, 200.00 extra)


def _setup(harness: FeedHarness) -> tuple[TwoAccounts, str]:
    bank = TwoAccounts(START)
    harness.use_transport(bank.transport())
    connection = harness.connect()
    _map_typed(harness, connection, "CHK-1", CHECKING, "checking")
    _map_typed(harness, connection, "LOAN-1", LOAN, "loan")
    harness.sync(connection)
    for path, name in (("expenses.interest", "Interest"), ("expenses.escrow", "Escrow")):
        resp = harness.client.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )
        assert resp.status_code == 201, resp.text
    return bank, connection


def _pay(harness: FeedHarness, how: str) -> None:
    if how == "split":
        body: dict[str, Any] = {
            "account": CHECKING,
            "category": "expenses.interest",
            "rrule": "FREQ=MONTHLY",
            "payee": "EXAMPLE MORTGAGE",
            "amount": "-1500.00",
            "lines": [
                {"category": f"[{LOAN}]", "amount": "-900.00", "memo": "Principal"},
                {"category": "expenses.interest", "amount": "-400.00"},
                {"category": "expenses.escrow", "amount": "-200.00"},
            ],
        }
    else:
        body = {
            "name": "Example mortgage",
            "payee": "EXAMPLE MORTGAGE",
            "account": CHECKING,
            "counterparty_account": LOAN,
            "amount": "-900.00",
            "rrule": "FREQ=MONTHLY",
        }
    resp = harness.client.post("/schedules", json={**body, "dtstart": today().isoformat()})
    assert resp.status_code == 201, resp.text


def _lender_reports(bank: TwoAccounts, rows: list[str]) -> None:
    bank.balance = AFTER
    bank.loan = [
        _lender_row(0, amount) | {"description": ("EXAMPLE MORTGAGE", "PRINCIPAL ONLY")[i]}
        for i, amount in enumerate(rows)
    ]


@pytest.mark.parametrize("how", ["split", "transfer"])
@pytest.mark.parametrize("order", ["rows_first", "leg_first"])
@pytest.mark.parametrize(
    "rows",
    [["1300.00", "200.00"], ["900.00"], []],
    ids=["two_rows", "one_row", "balance_only"],
)
def test_the_register_equals_the_lender_after_every_sync(
    harness: FeedHarness, how: str, order: str, rows: list[str]
) -> None:
    """Whatever rows the lender uses for a payment (two that sum to more
    than the leg, one equal to it, none at all), and whichever arrives
    first, each sync lands the loan on the lender's figure, and a sync with
    nothing new posts nothing."""
    bank, connection = _setup(harness)
    if order == "rows_first":
        _lender_reports(bank, rows)
        harness.sync(connection)
        assert _balance(harness.client, LOAN) == Decimal(AFTER)
        _pay(harness, how)
    else:
        _pay(harness, how)
        harness.sync(connection)  # the lender has not posted it yet
        assert _balance(harness.client, LOAN) == Decimal(START)
        _lender_reports(bank, rows)
    harness.sync(connection)
    assert _balance(harness.client, LOAN) == Decimal(AFTER)
    before = _rows(harness.client, LOAN)
    harness.sync(connection)
    assert _balance(harness.client, LOAN) == Decimal(AFTER)
    assert _rows(harness.client, LOAN) == before


@pytest.mark.parametrize("how", ["split", "transfer"])
def test_a_lender_row_that_settles_the_leg_in_the_same_sync_posts_nothing(
    harness: FeedHarness, how: str
) -> None:
    """The lender's own row settles the leg inside the import, before the
    comparison: no "Balance the lender reported" row beyond the opening."""
    bank, connection = _setup(harness)
    _pay(harness, how)
    _lender_reports(bank, ["900.00"])
    harness.sync(connection)
    assert _balance(harness.client, LOAN) == Decimal(AFTER)
    notes = [Decimal(r["amount"]) for r in _rows(harness.client, LOAN) if r["description"] == NOTE]
    assert notes == [Decimal(START)]


def test_a_split_line_on_a_feed_valued_property_follows_the_feed(harness: FeedHarness) -> None:
    """Property shares the rule (decisions 113, 190, 390): a `[House]` line
    paid from checking counts like any entry, and the next sync brings the
    house back to the figure its feed reports."""
    house = "assets.house"
    bank = TwoAccounts("410000.00")
    harness.use_transport(bank.transport())
    connection = harness.connect()
    _map_typed(harness, connection, "CHK-1", CHECKING, "checking")
    _map_typed(harness, connection, "LOAN-1", house, "property")
    harness.sync(connection)
    assert _balance(harness.client, house) == Decimal("410000.00")
    resp = harness.client.post(
        "/categories",
        json={"name": "Repairs", "type": "category_expense", "path": "expenses.repairs"},
    )
    assert resp.status_code == 201, resp.text
    resp = harness.client.post(
        "/schedules",
        json={
            "account": CHECKING,
            "category": "expenses.repairs",
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "payee": "EXAMPLE BUILDER",
            "amount": "-5000.00",
            "lines": [
                {"category": f"[{house}]", "amount": "-4000.00", "memo": "Improvement"},
                {"category": "expenses.repairs", "amount": "-1000.00"},
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    assert _balance(harness.client, house) == Decimal("414000.00")
    harness.sync(connection)  # the feed still reports the old value
    assert _balance(harness.client, house) == Decimal("410000.00")
    bank.balance = "413000.00"
    harness.sync(connection)
    assert _balance(harness.client, house) == Decimal("413000.00")


def _income(harness: FeedHarness) -> Decimal:
    spend = harness.client.get(
        "/charts/spending",
        params={"start": (today() - timedelta(days=40)).isoformat(), "end": today().isoformat()},
    )
    assert spend.status_code == 200, spend.text
    return Decimal(spend.json()["tiles"]["income"])


@pytest.mark.parametrize("how", ["split", "transfer"])
@pytest.mark.parametrize("order", ["rows_first", "leg_first"])
def test_lender_rows_that_repeat_an_entered_payment_ask_nothing_and_are_not_income(
    harness: FeedHarness, how: str, order: str
) -> None:
    """#1467: the lender's own rows for a payment entered from the paying
    account (a payment row and a principal-only row, neither equal to the
    leg) are not uncategorized income and ask for no category; a charge the
    lender adds (a fee) still does. The balance still equals the lender's."""
    bank, connection = _setup(harness)
    fee = _lender_row(0, "-25.00") | {"id": "FEE-1", "description": "LATE FEE"}
    if order == "leg_first":
        _pay(harness, how)
    _lender_reports(bank, ["1300.00", "200.00"])
    bank.loan.append(fee)
    bank.balance = "-199125.00"
    harness.sync(connection)
    if order == "rows_first":
        _pay(harness, how)
    harness.sync(connection)
    assert _balance(harness.client, LOAN) == Decimal("-199125.00")
    lender = {
        Decimal(r["amount"]): r
        for r in _rows(harness.client, LOAN)
        if r["description"] in ("EXAMPLE MORTGAGE", "PRINCIPAL ONLY", "LATE FEE")
        and r["origin"] == "import"
    }
    assert set(lender) == {Decimal("1300.00"), Decimal("200.00"), Decimal("-25.00")}
    for amount in (Decimal("1300.00"), Decimal("200.00")):
        assert lender[amount]["review_reason"] is None, lender[amount]
        assert lender[amount]["category_path"] == ADJUSTMENTS, lender[amount]
    assert lender[Decimal("-25.00")]["review_reason"] == "uncategorized"
    assert _income(harness) == 0
    # The default is automation, never a person's choice (decision 403).
    badges = {
        Decimal(r["amount"]): r["category_source"]
        for r in harness.client.get(
            "/transactions",
            params={"account": LOAN, "with_category_provenance": True, "limit": 50},
        ).json()["items"]
    }
    assert badges[Decimal("1300.00")] == badges[Decimal("200.00")] == "deterministic"


def _category_id(harness: FeedHarness, path: str, name: str) -> str:
    resp = harness.client.post(
        "/categories", json={"name": name, "type": "category_expense", "path": path}
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def test_a_rule_made_later_files_a_defaulted_lender_row(harness: FeedHarness) -> None:
    """A row born in Balance adjustments by the loan default is automation's
    category, so a categorize rule made later applies to it (decision 403)."""
    bank, connection = _setup(harness)
    _lender_reports(bank, ["1300.00"])
    harness.sync(connection)
    target = _category_id(harness, "expenses.mortgage", "Mortgage")
    rule = harness.client.post(
        "/rules",
        json={
            "type": "categorize",
            "match_field": "payee_or_description",
            "match_mode": "prefix",
            "match_text": "EXAMPLE MORTGAGE",
            "category_id": target,
            "activate": True,
        },
    )
    assert rule.status_code == 201, rule.text
    rule_id = rule.json()["id"]
    dry = harness.client.post(
        f"/rules/{rule_id}/apply-history", json={"dry_run": True, "posted": "correct"}
    ).json()
    assert dry["skipped_user_categorized"] == 0, dry
    assert dry["posted"] == 1, dry
    done = harness.client.post(
        f"/rules/{rule_id}/apply-history", json={"dry_run": False, "posted": "correct"}
    )
    assert done.status_code == 200, done.text
    (row,) = [r for r in _rows(harness.client, LOAN) if r["description"] == "EXAMPLE MORTGAGE"]
    assert row["category_path"] == "expenses.mortgage"
    assert _balance(harness.client, LOAN) == Decimal(AFTER)
