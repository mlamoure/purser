"""A scheduled transfer settles on the first bank row that fits it, from
either account, before or after entry (#1535, decision 422).

The owner's rule: "a scheduled transaction should match before or after the
actual arrives, as long as it's in the parameters of the scheduled
transaction." A card payment schedule (checking -> card, amount match
``any``, ``match_days`` 3, no payee) whose card issuer reports the payment
before the paying bank used to count it twice: the entered occurrence on the
card and the issuer's own row, filed as income. With both accounts fed, the
issuer's row was no candidate (decision 405) and a scheduled transfer waited
for both banks (decision 244).

Who, for a transfer schedule with no payee: on the leg the money goes to, a
transfer word or the other account's name in the bank text; on the leg it
comes from, only the other account's name (a checking account carries many
"PAYMENT" debits for other billers). Synthetic data only; dates are anchored
in June 2026 as in ``tests/test_schedule_transfer_signal``.
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text

from purser import due_entries
from purser.db import get_sessionmaker
from purser.models import Transaction
from tests.conftest import PinnedClock
from tests.test_schedule_transfer_signal import (
    _confirmed_events_for,
    _june_instance,
    _nightly,
    _transfer_schedule,
)
from tests.test_schedule_transfer_signal import _row as _tx_state
from tests.test_transfer_pair_suggestions import (
    _categorize_pass,
    _categorize_rule,
    _file_by_payee_memory,
)
from tests.test_transfers import SETUP_TOKEN, Harness, _epoch

CHECKING = "assets.checking"
SAVINGS = "assets.savings"
CARD = "liabilities.card"
# Unlike any bank text below, so a row agrees on who only by the rule under
# test, never by its likeness to the schedule's name.
NAME = "Monthly settle-up"
ISSUER_TEXT = "AUTOPAY PAYMENT - THANK YOU"


@pytest.fixture(autouse=True)
def _after_june_payments(pinned_clock: PinnedClock) -> None:
    # Creating a schedule on its due day would book a second payment for the
    # current month; the June slot is seeded by hand.
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))


def _row(row_id: str, amount: str, description: str, day: int = 20, **extra: Any) -> dict[str, Any]:
    return {
        "id": row_id,
        "posted": _epoch(day),
        "amount": amount,
        "description": description,
        **extra,
    }


def _payload(
    checking: list[dict[str, Any]] | None = None,
    card: list[dict[str, Any]] | None = None,
    savings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "errors": [],
        "accounts": [
            {
                "id": external_id,
                "name": f"Example {external_id}",
                "currency": "USD",
                "org": {"name": "Example Financial"},
                "transactions": rows or [],
            }
            for external_id, rows in (("chk", checking), ("card", card), ("sav", savings))
        ],
    }


def _connected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, auto_match: str = "when_certain"
) -> tuple[Harness, str]:
    harness = Harness(client, monkeypatch)
    response = client.put("/config", json={"auto_match": auto_match})
    assert response.status_code == 200, response.text
    harness.use_payload(_payload())
    response = client.post("/connections", json={"setup_token": SETUP_TOKEN})
    assert response.status_code == 201, response.text
    connection_id = response.json()["id"]
    harness.sync(connection_id)
    for external_id, path, kind, name in (
        ("chk", CHECKING, "checking", "Example Checking"),
        ("card", CARD, "credit_card", "Example Card"),
        ("sav", SAVINGS, "savings", "Example Savings"),
    ):
        response = client.post(
            f"/connections/{connection_id}/map",
            json={"external_id": external_id, "create": {"name": name, "type": kind, "path": path}},
        )
        assert response.status_code == 200, response.text
    for name, kind, path in (
        ("Other income", "category_income", "income.other"),
        ("Utilities", "category_expense", "expenses.utilities"),
    ):
        response = client.post("/categories", json={"name": name, "type": kind, "path": path})
        assert response.status_code == 201, response.text
    return harness, connection_id


def _occurrence(
    client: TestClient,
    clock: PinnedClock,
    *,
    entered: bool,
    account: str = CHECKING,
    **match: Any,
) -> str:
    """The June 20 occurrence of a 1200.00 card payment schedule with no
    payee: entered (pending) on June 22, or still expected on June 19, the
    day before it is due."""
    clock.set(datetime(2026, 6, 22 if entered else 19, 15, tzinfo=UTC))
    schedule_id = _transfer_schedule(
        client,
        name=NAME,
        account=account,
        counterparty_account=CARD,
        amount="-1200.00",
        autopost_policy="auto_post",
        **{"amount_match": "any", "match_days": 3, **match},
    )
    if not entered:
        # Created before its due day, the schedule materializes the slot.
        with get_sessionmaker()() as session:
            return str(
                session.scalars(
                    select(Transaction.id).where(
                        Transaction.schedule_id == uuid.UUID(schedule_id),
                        Transaction.occurrence_date == date(2026, 6, 20),
                        Transaction.status == "expected",
                    )
                ).one()
            )
    expected_id = _june_instance(schedule_id)
    due_entries.run_job()
    row = client.get(f"/transactions/{expected_id}").json()
    assert (row["status"], row["is_transfer"]) == ("pending", True)
    return expected_id


def _due(clock: PinnedClock) -> None:
    """June 22: the occurrence is past due, and due entry has run."""
    clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))
    due_entries.run_job()


def _rows(client: TestClient, account: str) -> list[tuple[str, str, str | None]]:
    response = client.get("/transactions", params={"account": account})
    assert response.status_code == 200, response.text
    return sorted(
        (row["amount"], row["status"], row["transfer_account_path"] or row["category_path"])
        for row in response.json()["items"]
    )


def _balance(client: TestClient, account: str) -> Decimal:
    accounts = client.get("/accounts", params={"include_balances": True}).json()
    return Decimal(next(a["balance"] for a in accounts if a["path"] == account))


def _matches(engine: Engine, expected_id: str) -> list[tuple[str, str | None]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT state, review_reason FROM matches WHERE expected_id = :e"
                " ORDER BY created_at"
            ),
            {"e": expected_id},
        ).all()
    return [(r[0], r[1]) for r in rows]


def _settled_once(client: TestClient, engine: Engine, expected_id: str, entered: bool) -> None:
    """One transfer of 1500.00 between the two accounts, each bank row in it,
    the occurrence settled once."""
    assert _rows(client, CHECKING) == [("-1500.0000", "posted", CARD)]
    assert _rows(client, CARD) == [("1500.0000", "posted", CHECKING)]
    assert _balance(client, CHECKING) == Decimal("-1500.00")
    assert _balance(client, CARD) == Decimal("1500.00")
    if entered:
        row = client.get(f"/transactions/{expected_id}").json()
        assert row["status"] == "posted" and row["amount"] in ("-1500.0000", "1500.0000")
    else:
        assert _confirmed_events_for(engine, expected_id) == 1


@pytest.mark.parametrize("filed", [None, "rule", "payee_memory"])
def test_the_issuer_s_row_settles_an_entered_payment_and_the_bank_s_row_joins(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    filed: str | None,
) -> None:
    """The observed case: entered, then the card issuer reports a different
    amount first. Its row is absorbed at the bank's amount, and the paying
    bank's row joins the other side when it comes. A row that a rule or the
    "earlier rows" default filed first is taken all the same (point 4): the
    rows already waiting when this ships settle on the next pass."""
    harness, connection_id = _connected(client, monkeypatch)
    issuer = _row("card-pay", "1500.00", ISSUER_TEXT)
    if filed is None:
        expected_id = _occurrence(client, pinned_clock, entered=True)
        harness.use_payload(_payload(card=[issuer]))
        harness.sync(connection_id)
    else:
        harness.use_payload(_payload(card=[issuer]))
        harness.sync(connection_id)
        if filed == "rule":
            _categorize_rule(client, "AUTOPAY", "income.other")
            _categorize_pass()
        else:
            row_id = client.get("/transactions", params={"account": CARD}).json()["items"][0]["id"]
            _file_by_payee_memory(row_id, "income.other")
        assert _rows(client, CARD) == [("1500.0000", "posted", "income.other")]
        expected_id = _occurrence(client, pinned_clock, entered=True)
        _nightly()

    assert _rows(client, CARD) == [("1500.0000", "posted", CHECKING)]
    assert _rows(client, CHECKING) == [("-1500.0000", "posted", CARD)]
    assert _balance(client, CARD) == Decimal("1500.00")

    harness.use_payload(
        _payload(checking=[_row("chk-pay", "-1500.00", "ONLINE PAYMENT", 21)], card=[issuer])
    )
    harness.sync(connection_id)
    _nightly()
    _settled_once(client, migrated_engine, expected_id, entered=True)


@pytest.mark.parametrize("entered", [True, False])
def test_a_row_a_person_categorized_is_left_alone(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    entered: bool,
) -> None:
    """A category a person chose is theirs to give up: entered, the join
    leaves the row alone; expected, the row is proposed, never settled."""
    harness, connection_id = _connected(client, monkeypatch)
    if not entered:
        pinned_clock.set(datetime(2026, 6, 19, 15, tzinfo=UTC))
    issuer = _row("card-pay", "1500.00", ISSUER_TEXT, 20 if entered else 18)
    harness.use_payload(_payload(card=[issuer]))
    harness.sync(connection_id)
    row_id = client.get("/transactions", params={"account": CARD}).json()["items"][0]["id"]
    response = client.patch(f"/transactions/{row_id}", json={"category": "income.other"})
    assert response.status_code == 200, response.text
    expected_id = _occurrence(client, pinned_clock, entered=entered)
    _nightly()
    assert ("1500.0000", "posted", "income.other") in _rows(client, CARD)
    if entered:
        assert ("-1200.0000", "pending", CARD) in _rows(client, CHECKING)
    else:
        assert [state for state, _ in _matches(migrated_engine, expected_id)] == ["proposed"]


def test_the_issuer_s_row_before_the_due_date_settles_the_expected_occurrence(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    """The issuer's row two days before the due date, within ``match_days``,
    settles the occurrence while it is still expected: nothing is entered on
    its date. The row is held for the paying bank's row (decision 65): it is
    one side of the payment, and becomes a transfer only when that row comes
    and the two merge, the match moving to the merge."""
    harness, connection_id = _connected(client, monkeypatch)
    expected_id = _occurrence(client, pinned_clock, entered=False)
    issuer = _row("card-pay", "1500.00", ISSUER_TEXT, 18)
    harness.use_payload(_payload(card=[issuer]))
    harness.sync(connection_id)
    assert [state for state, _ in _matches(migrated_engine, expected_id)] == ["confirmed"]
    _due(pinned_clock)
    status, settled_by = _tx_state(migrated_engine, expected_id)
    assert status == "void" and settled_by is not None
    assert _rows(client, CHECKING) == []
    assert _balance(client, CARD) == Decimal("1500.00")

    harness.use_payload(
        _payload(checking=[_row("chk-pay", "-1500.00", "ONLINE PAYMENT", 21)], card=[issuer])
    )
    harness.sync(connection_id)
    _nightly()
    _settled_once(client, migrated_engine, expected_id, entered=False)


@pytest.mark.parametrize("entered", [True, False])
def test_the_paying_bank_s_row_naming_the_card_settles_alone(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    entered: bool,
) -> None:
    """Either account: the paying bank's row settles first when its text
    names the card account."""
    harness, connection_id = _connected(client, monkeypatch)
    expected_id = _occurrence(client, pinned_clock, entered=entered)
    paying = _row("chk-pay", "-1500.00", "EXAMPLE CARD EPAYMENT", 20 if entered else 19)
    harness.use_payload(_payload(checking=[paying]))
    harness.sync(connection_id)
    if entered:
        assert _rows(client, CHECKING) == [("-1500.0000", "posted", CARD)]
        assert _rows(client, CARD) == [("1500.0000", "posted", CHECKING)]
    else:
        assert [state for state, _ in _matches(migrated_engine, expected_id)] == ["confirmed"]
        _due(pinned_clock)

    harness.use_payload(
        _payload(checking=[paying], card=[_row("card-pay", "1500.00", ISSUER_TEXT, 21)])
    )
    harness.sync(connection_id)
    _nightly()
    _settled_once(client, migrated_engine, expected_id, entered=entered)


def test_a_generic_payment_debit_waits_for_the_issuer_s_row(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    """A checking debit worded only "ONLINE PAYMENT", at another amount than
    the estimate, is nothing to the card payment: every biller's payment looks
    like it. When the issuer's row comes the two match the payment."""
    harness, connection_id = _connected(client, monkeypatch)
    expected_id = _occurrence(client, pinned_clock, entered=True)
    paying = _row("chk-pay", "-1500.00", "ONLINE PAYMENT")
    harness.use_payload(_payload(checking=[paying]))
    harness.sync(connection_id)
    _nightly()
    assert ("-1200.0000", "pending", CARD) in _rows(client, CHECKING)
    assert _matches(migrated_engine, expected_id) == []

    harness.use_payload(
        _payload(checking=[paying], card=[_row("card-pay", "1500.00", ISSUER_TEXT, 21)])
    )
    harness.sync(connection_id)
    _nightly()
    _nightly()
    _settled_once(client, migrated_engine, expected_id, entered=True)


@pytest.mark.parametrize("bill", [False, True])
@pytest.mark.parametrize("entered", [True, False])
def test_another_biller_s_payment_debit_is_not_taken(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    entered: bool,
    bill: bool,
) -> None:
    """A utility's "PAYMENT" debit on checking inside ``match_days`` is not
    the card payment, whether or not the utility has its own bill."""
    harness, connection_id = _connected(client, monkeypatch)
    if bill:
        pinned_clock.set(datetime(2026, 6, 18, 15, tzinfo=UTC))
        response = client.post(
            "/schedules",
            json={
                "payee": "Example Utility",
                "account": CHECKING,
                "category": "expenses.utilities",
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=19",
                "dtstart": "2026-06-19",
                "amount_type": "fixed",
                "amount": "-85.00",
                "autopost_policy": "wait_for_match",
            },
        )
        assert response.status_code == 201, response.text
    expected_id = _occurrence(client, pinned_clock, entered=entered)
    utility = _row("util", "-85.00", "EXAMPLE UTILITY PAYMENT", 19)
    harness.use_payload(_payload(checking=[utility]))
    harness.sync(connection_id)
    _nightly()
    assert ("-85.0000", "posted", CARD) not in _rows(client, CHECKING)
    if entered:
        assert ("-1200.0000", "pending", CARD) in _rows(client, CHECKING)
    assert "confirmed" not in [state for state, _ in _matches(migrated_engine, expected_id)]


@pytest.mark.parametrize("entered", [True, False])
def test_a_card_refund_is_not_the_payment(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    entered: bool,
) -> None:
    """A credit on the card near the due date with no transfer word is no
    payment under ``any``, whatever its amount."""
    harness, connection_id = _connected(client, monkeypatch)
    expected_id = _occurrence(client, pinned_clock, entered=entered)
    harness.use_payload(_payload(card=[_row("refund", "1150.00", "EXAMPLE STORE REFUND", 19)]))
    harness.sync(connection_id)
    _nightly()
    assert ("1150.0000", "posted", CHECKING) not in _rows(client, CARD)
    if entered:
        assert ("1200.0000", "pending", CHECKING) in _rows(client, CARD)
    assert "confirmed" not in [state for state, _ in _matches(migrated_engine, expected_id)]


@pytest.mark.parametrize(
    "match", [{"amount_match": "exact"}, {"amount_match": "within", "within_amount": "50.00"}]
)
def test_an_issuer_amount_outside_the_amount_match_is_asked_about(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    match: dict[str, str],
) -> None:
    """The issuer's row is now a candidate (decision 405 is gone): outside
    the amount match it is a Payment variations card, never settled."""
    harness, connection_id = _connected(client, monkeypatch)
    expected_id = _occurrence(client, pinned_clock, entered=True, **match)
    harness.use_payload(_payload(card=[_row("card-pay", "1500.00", ISSUER_TEXT)]))
    harness.sync(connection_id)
    _nightly()
    assert _matches(migrated_engine, expected_id) == [("proposed", "price_changed")]
    assert ("1200.0000", "pending", CHECKING) in _rows(client, CARD)
    assert ("1500.0000", "posted", CHECKING) not in _rows(client, CARD)


@pytest.mark.parametrize("entered", [True, False])
def test_under_recommend_the_first_row_is_asked_about(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    entered: bool,
) -> None:
    harness, connection_id = _connected(client, monkeypatch, auto_match="recommend")
    expected_id = _occurrence(client, pinned_clock, entered=entered)
    harness.use_payload(_payload(card=[_row("card-pay", "1500.00", ISSUER_TEXT, 19)]))
    harness.sync(connection_id)
    _nightly()
    assert ("1500.0000", "posted", CHECKING) not in _rows(client, CARD)
    if entered:
        # The join offers the issuer's row to the entered transfer's card
        # side as its one card.
        assert _matches(migrated_engine, expected_id) == []
        issuer_id = client.get("/transactions", params={"account": CARD, "status": "posted"})
        (row_id,) = [r["id"] for r in issuer_id.json()["items"] if r["amount"] == "1500.0000"]
        (card,) = client.get("/suggestions").json()
        assert card["kind"] == "transfer_pair"
        assert (card["draft"]["outgoing_id"], card["draft"]["incoming_id"]) == (expected_id, row_id)
    else:
        # Its card waits the transfer window for the paying bank's row, as
        # any row held for a fed account does (decision 396).
        assert _matches(migrated_engine, expected_id) == [("proposed", "recommend")]


def test_a_bank_pending_row_settles_once_it_posts(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    harness, connection_id = _connected(client, monkeypatch)
    expected_id = _occurrence(client, pinned_clock, entered=False)
    issuer = _row("card-pay", "1500.00", ISSUER_TEXT, 18)
    harness.use_payload(_payload(card=[{**issuer, "pending": True}]))
    harness.sync(connection_id)
    assert [state for state, _ in _matches(migrated_engine, expected_id)] == ["proposed"]

    harness.use_payload(_payload(card=[issuer]))
    harness.sync(connection_id)
    assert "confirmed" in [state for state, _ in _matches(migrated_engine, expected_id)]
    assert _confirmed_events_for(migrated_engine, expected_id) == 1


def test_two_entered_payments_to_one_card_leave_its_row_to_a_person(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch, pinned_clock: PinnedClock
) -> None:
    """Two payee-less ``any`` schedules into the same card, both entered: the
    issuer's row fits both, so it settles neither."""
    harness, connection_id = _connected(client, monkeypatch)
    _occurrence(client, pinned_clock, entered=True)
    _occurrence(client, pinned_clock, entered=True, account=SAVINGS)
    harness.use_payload(_payload(card=[_row("card-pay", "1500.00", ISSUER_TEXT)]))
    harness.sync(connection_id)
    _nightly()
    card = _rows(client, CARD)
    assert ("1500.0000", "posted", CHECKING) not in card
    assert ("1500.0000", "posted", SAVINGS) not in card
    assert card.count(("1200.0000", "pending", CHECKING)) == 1
    assert card.count(("1200.0000", "pending", SAVINGS)) == 1


@pytest.mark.parametrize("target,mode", [(CARD, "when_certain"), (SAVINGS, "recommend")])
def test_forecast_keeps_the_debit_until_the_paying_bank_reports_it(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    target: str,
    mode: str,
) -> None:
    from tests.test_charts import _chart
    from tests.test_charts import _row as record
    from tests.test_register_forecast import _activity
    from tests.test_schedule_transfer_signal import _matches as matches

    harness, connection = _connected(client, monkeypatch, auto_match=mode)
    pinned_clock.set(datetime(2026, 6, 18, 15, tzinfo=UTC))
    record(client, CHECKING, "1000", date(2026, 6, 17), category="income.other")
    record(
        client,
        CHECKING,
        "-300",
        date(2026, 6, 24),
        category="expenses.utilities",
        status="expected",
    )
    account = next(a for a in client.get("/accounts").json() if a["path"] == CHECKING)
    assert (
        client.patch(f"/accounts/{account['id']}", json={"min_balance": "650"}).status_code == 200
    )
    schedule = _transfer_schedule(client, name=NAME, counterparty_account=target, amount="-100.00")
    entry = client.get(f"/schedules/{schedule}").json()["instances"][0]["transaction_id"]
    credit = _row("credit", "100.00", ISSUER_TEXT, 19)
    readings = []
    for day in range(18, 24):
        pinned_clock.set(datetime(2026, 6, day, 15, tzinfo=UTC))
        if day in (19, 23):
            debit = [_row("debit", "-100.00", "ONLINE PAYMENT", 23)] if day == 23 else []
            harness.use_payload(
                _payload(checking=debit, **{"card" if target == CARD else "savings": [credit]})
            )
            harness.sync(connection)
        if day == 19:
            if mode == "recommend":
                ((proposal, _, _),) = matches(migrated_engine, entry)
                assert client.post(f"/matching/{proposal}/confirm").status_code == 200
            assert [state for state, _ in _matches(migrated_engine, entry)] == ["confirmed"]
        forecast = client.get("/forecast", params={"account": CHECKING, "days": 8}).json()
        points = {d["date"]: Decimal(d["balance"]) for d in forecast["days"]}
        readings.append((points["2026-06-23"], points["2026-06-24"], forecast["first_shortfall"]))
        assert _balance(client, CHECKING) == Decimal("900" if day == 23 else "1000")
        if day == 21:
            chart = _chart(client, account["id"], history="off", forecast=30)
            line = {p["date"]: Decimal(p["value"]) for p in chart["points"] if p["forecast"]}
            assert line["2026-06-23"] == Decimal("900")
            assert line["2026-06-24"] == Decimal("600")
            # The bill reflects the debit without reopening the settled payment.
            (bill,) = _activity(client, register_section="ahead", forecast_days=7)["items"]
            assert Decimal(bill["amount"]) == Decimal("-300")
            assert Decimal(bill["projected_balance"]) == Decimal("600")
    assert readings == [(Decimal("900"), Decimal("600"), "2026-06-24")] * 6


@pytest.mark.parametrize(
    "debit,expected", [(None, "-1500"), ("-1500", "-1500"), ("-1499", "-2999")]
)
def test_forecast_uses_the_matched_amount_until_an_exact_debit_or_the_window_ends(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    pinned_clock: PinnedClock,
    debit: str | None,
    expected: str,
) -> None:
    from tests.test_forecast_other_side import _ends_at

    harness, connection = _connected(client, monkeypatch)
    _occurrence(client, pinned_clock, entered=False)
    credit = _row("credit", "1500.00", ISSUER_TEXT, 19)
    harness.use_payload(_payload(card=[credit]))
    harness.sync(connection)
    if debit:
        pending = _row("debit", debit, "ONLINE PAYMENT", 19, pending=True)
        harness.use_payload(_payload(card=[credit], checking=[pending]))
        harness.sync(connection)
    pinned_clock.set(datetime(2026, 6, 24, 15, tzinfo=UTC))
    assert _ends_at(client, CARD) == Decimal("1500")
    assert _ends_at(client, CHECKING) == Decimal(expected)
    pinned_clock.set(datetime(2026, 6, 25, 15, tzinfo=UTC))
    assert _ends_at(client, CHECKING) == Decimal(debit or "0")
