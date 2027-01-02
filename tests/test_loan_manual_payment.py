"""A manual transaction on a loan or property with a feed never waits for a bank
row, and the figure its feed reports is compared with the whole register
(#1660, decision 469).

Its feed reports a balance, so no bank row settles the entry. Left out of the
comparison, it was counted twice: once as entered, once in the row Purser posts
to make the register equal the reported figure. Synthetic data only.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from purser import assets, db, due_entries, hand_entries, matching, webhooks
from purser.core.ledger import Origin
from purser.models import Match, Transaction
from tests.conftest import PinnedClock, today
from tests.test_feed import FeedHarness, _map_typed, account_of, multi_payload_of
from tests.test_feed import feed_env as feed_env
from tests.test_feed import harness as harness
from tests.test_hand_entered import _late_ids
from tests.test_loan_ledger import (
    CHECKING,
    LOAN,
    NOTE,
    TwoAccounts,
    _balance,
    _connect_loan,
    _lender_row,
    _loan_payload,
    _rows,
)

PAYMENT = "expenses.loan_pay"
HOUSE = "assets.house"


def _category(harness: FeedHarness) -> None:
    resp = harness.client.post(
        "/categories", json={"name": "Loan payment", "type": "category_expense", "path": PAYMENT}
    )
    assert resp.status_code == 201, resp.text


def _enter(
    harness: FeedHarness,
    account: str = LOAN,
    amount: str = "100.00",
    on: date | None = None,
    *,
    status: str = "expected",
) -> dict[str, Any]:
    """A one-sided manual transaction, as the register's form records it."""
    resp = harness.client.post(
        "/transactions",
        json={
            "account": account,
            "category": PAYMENT,
            "amount": amount,
            "date": (on or today()).isoformat(),
            "status": status,
        },
    )
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body


def _loan(harness: FeedHarness) -> str:
    connection = _connect_loan(harness, "-1000.00")
    _category(harness)
    return connection


def _reports(harness: FeedHarness, connection: str, balance: str) -> None:
    harness.use_payload(_loan_payload(balance))
    harness.sync(connection)


def _adjustments(harness: FeedHarness, account: str = LOAN) -> list[Decimal]:
    """What the feed's figures posted after the opening, oldest first."""
    rows = [
        r for r in _rows(harness.client, account) if r["value_change"] or r["origin"] == "import"
    ]
    return [Decimal(r["amount"]) for r in reversed(rows)][1:]


def _account(harness: FeedHarness, ref: str) -> dict[str, Any]:
    listed = harness.client.get("/accounts", params={"include_balances": True}).json()
    ref_id = next(a["id"] for a in listed if a["path"] == ref)
    body: dict[str, Any] = harness.client.get(f"/accounts/{ref_id}").json()
    return body


def test_a_payment_entered_before_the_lender_reports_it_counts_once(harness: FeedHarness) -> None:
    connection = _loan(harness)
    entered = _enter(harness)
    assert entered["status"] == "pending"
    assert _balance(harness.client, LOAN) == Decimal("-900.00")
    _reports(harness, connection, "-900.00")
    assert _balance(harness.client, LOAN) == Decimal("-900.00")
    assert _adjustments(harness) == []
    _reports(harness, connection, "-900.00")
    assert _balance(harness.client, LOAN) == Decimal("-900.00")
    assert _adjustments(harness) == []


@pytest.mark.parametrize("kind", ["loan", "property"])
@pytest.mark.parametrize("status", ["expected", "posted"])
def test_a_manual_transaction_there_waits_for_nothing(
    harness: FeedHarness, kind: str, status: str
) -> None:
    """No waiting ring, no row in Not cleared, and none late."""
    client = harness.client
    path = LOAN if kind == "loan" else HOUSE
    harness.use_payload(_loan_payload("1000.00"))
    connection = harness.connect()
    _map_typed(harness, connection, "LOAN-1", path, kind)
    harness.sync(connection)
    _category(harness)
    entered = _enter(harness, path, on=today() - timedelta(days=60), status=status)
    assert entered["status"] == "pending"
    harness.use_payload(_loan_payload("1100.00"))
    harness.sync(connection)
    assert _balance(client, path) == Decimal("1100.00")
    assert _adjustments(harness, path) == []

    row = client.get(f"/transactions/{entered['id']}").json()
    assert row["waiting_for_bank"] is False
    assert row["clearing_status"] is None
    unmatched = client.get("/transactions", params={"account": path, "status": "unmatched"})
    assert [(r["id"], r["unmatched"]) for r in unmatched.json()["items"]] == []
    everywhere = client.get("/transactions", params={"status": "unmatched"}).json()["items"]
    assert everywhere == []
    (listed,) = client.get("/matching/unmatched", params={"direction": "expected"}).json()
    assert (listed["late"], listed["attention"]) == (False, None)
    with db.get_sessionmaker()() as session:
        assert matching.late_expected_count(session) == 0
        assert matching.late_expected_count(session, entries=True) == 0
    posted = client.post(f"/transactions/{entered['id']}/post")
    assert posted.json()["detail"] == due_entries.STAYS_PENDING
    harness.sync(connection)
    assert _balance(client, path) == Decimal("1100.00")


def test_the_balance_summary_has_nothing_left_to_explain(harness: FeedHarness) -> None:
    connection = _loan(harness)
    _enter(harness)
    _reports(harness, connection, "-900.00")
    comparison = _account(harness, LOAN)["bank_snapshot"]["comparison"]
    assert Decimal(comparison["purser_balance"]) == Decimal("-900.00")
    assert Decimal(comparison["difference"]) == 0
    assert Decimal(comparison["unexplained_difference"]) == 0
    assert comparison["not_cleared_count"] == 0


def test_an_entry_already_doubled_is_put_right_by_the_next_report(harness: FeedHarness) -> None:
    """A loan left 100.00 off before this rule: the entry is the same pending
    row, so the next sync posts the difference back and nothing is rewritten."""
    connection = _loan(harness)
    entered = _enter(harness)
    with db.get_sessionmaker().begin() as session:
        assets.record_value_change(
            session,
            account_ref=LOAN,
            as_of=today(),
            amount=Decimal("100.00"),
            token=None,
            note=NOTE,
            origin=Origin.IMPORT,
            today=today(),
        )
    assert _balance(harness.client, LOAN) == Decimal("-800.00")
    _reports(harness, connection, "-900.00")
    assert _balance(harness.client, LOAN) == Decimal("-900.00")
    assert _adjustments(harness) == [Decimal("100.00"), Decimal("-100.00")]
    kept = harness.client.get(f"/transactions/{entered['id']}").json()
    assert (kept["status"], kept["amount"]) == ("pending", entered["amount"])
    _reports(harness, connection, "-900.00")
    assert len(_adjustments(harness)) == 2


@pytest.mark.parametrize("sends_row", [False, True], ids=["balance_only", "sends_rows"])
def test_a_sync_before_the_lender_books_the_payment(harness: FeedHarness, sends_row: bool) -> None:
    """The register follows the lender at each sync, as for a transfer or a
    split line (decision 390): the two rows cancel, also where the lender's
    own row then settles the entry."""
    connection = _loan(harness)
    _enter(harness)
    _reports(harness, connection, "-1000.00")
    assert _balance(harness.client, LOAN) == Decimal("-1000.00")
    rows = [_lender_row(0, "100.00")] if sends_row else []
    harness.use_payload(_loan_payload("-900.00", rows))
    harness.sync(connection)
    assert _balance(harness.client, LOAN) == Decimal("-900.00")
    assert _adjustments(harness) == [Decimal("-100.00"), Decimal("100.00")]


def test_a_payment_entered_after_the_lender_reported_it_stays(harness: FeedHarness) -> None:
    """The person's own second entry. Nothing removes, merges or voids it; it
    counts until the next report, which again moves the register to the
    lender's figure with a row of Purser's own."""
    connection = _loan(harness)
    _reports(harness, connection, "-900.00")
    assert _adjustments(harness) == [Decimal("100.00")]
    entered = _enter(harness)
    assert _balance(harness.client, LOAN) == Decimal("-800.00")
    comparison = _account(harness, LOAN)["bank_snapshot"]["comparison"]
    assert Decimal(comparison["difference"]) == Decimal("100.00")
    assert Decimal(comparison["unexplained_difference"]) == Decimal("100.00")
    assert comparison["not_cleared_count"] == 0

    _reports(harness, connection, "-900.00")
    assert _balance(harness.client, LOAN) == Decimal("-900.00")
    assert _adjustments(harness) == [Decimal("100.00"), Decimal("-100.00")]
    kept = harness.client.get(f"/transactions/{entered['id']}").json()
    assert (kept["status"], kept["amount"]) == ("pending", entered["amount"])


@pytest.mark.parametrize("early", [False, True], ids=["on_its_date", "lender_books_it_early"])
def test_a_payment_dated_ahead_counts_from_its_date(
    harness: FeedHarness, pinned_clock: PinnedClock, early: bool
) -> None:
    """A fetch is stamped with the real time, so the entry is made three days
    back and its date is the real today."""
    pinned_clock.advance(timedelta(days=-3))
    connection = _loan(harness)
    entered = _enter(harness, on=today() + timedelta(days=3))
    assert entered["status"] == "expected"
    figure = "-900.00" if early else "-1000.00"
    _reports(harness, connection, figure)
    assert _balance(harness.client, LOAN) == Decimal(figure)

    pinned_clock.advance(timedelta(days=3))
    due_entries.run_job()
    row = harness.client.get(f"/transactions/{entered['id']}").json()
    assert (row["status"], row["waiting_for_bank"]) == ("pending", False)
    assert _balance(harness.client, LOAN) == Decimal(figure) + Decimal("100.00")
    _reports(harness, connection, "-900.00")
    assert _balance(harness.client, LOAN) == Decimal("-900.00")
    assert _adjustments(harness) == ([Decimal("100.00"), Decimal("-100.00")] if early else [])


def test_a_lender_row_of_exactly_the_amount_settles_the_entry_in_the_import(
    harness: FeedHarness,
) -> None:
    """Before the comparison: settled only by the matching pass after it, the
    pair would already be covered by an adjustment and the register would end
    100.00 off."""
    connection = _loan(harness)
    entered = _enter(harness)
    harness.use_payload(_loan_payload("-900.00", [_lender_row(0, "100.00")]))
    harness.sync(connection)
    assert _balance(harness.client, LOAN) == Decimal("-900.00")
    settled = harness.client.get(f"/transactions/{entered['id']}").json()
    assert settled["status"] == "posted", settled
    assert settled["category_path"] == PAYMENT
    (payment,) = [r for r in _rows(harness.client, LOAN) if r["description"] != NOTE]
    assert Decimal(payment["amount"]) == Decimal("100.00")


def test_a_lender_row_a_person_matches_later_is_put_right_by_the_next_report(
    harness: FeedHarness,
) -> None:
    """Two rows fit, so the pair is a question. Both count meanwhile and the
    register stays on the lender's figure; the answer takes the entry out and
    the next report follows the lender again."""
    client = harness.client
    connection = _loan(harness)
    entered = _enter(harness)
    lender = [_lender_row(0, "100.00"), _lender_row(1, "100.00")]
    harness.use_payload(_loan_payload("-800.00", lender))
    harness.sync(connection)
    assert _balance(client, LOAN) == Decimal("-800.00")
    with db.get_sessionmaker()() as session:
        proposed = session.scalars(
            select(Match).where(
                Match.state == "proposed", Match.expected_id == uuid.UUID(entered["id"])
            )
        ).one()
    confirmed = client.post(f"/matching/{proposed.id}/confirm")
    assert confirmed.status_code == 200, confirmed.text
    harness.sync(connection)
    assert _balance(client, LOAN) == Decimal("-800.00")


def test_a_bill_its_schedule_entered_on_the_loan_counts_once(harness: FeedHarness) -> None:
    """The same comparison: a one-sided occurrence entered on its date."""
    connection = _loan(harness)
    resp = harness.client.post(
        "/schedules",
        json={
            "name": "Loan payment",
            "account": LOAN,
            "category": PAYMENT,
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "amount": "100.00",
        },
    )
    assert resp.status_code == 201, resp.text
    due_entries.run_job()
    assert _balance(harness.client, LOAN) == Decimal("-900.00")
    _reports(harness, connection, "-900.00")
    assert _balance(harness.client, LOAN) == Decimal("-900.00")
    assert _adjustments(harness) == []


def test_a_checking_account_s_manual_payment_still_waits(harness: FeedHarness) -> None:
    bank = TwoAccounts("-1000.00")
    harness.use_transport(bank.transport())
    connection = harness.connect()
    _map_typed(harness, connection, "CHK-1", CHECKING, "checking")
    _map_typed(harness, connection, "LOAN-1", LOAN, "loan")
    harness.sync(connection)
    _category(harness)
    entered = _enter(harness, CHECKING, "-100.00")
    harness.sync(connection)
    row = harness.client.get(f"/transactions/{entered['id']}").json()
    assert (row["status"], row["waiting_for_bank"]) == ("pending", True)
    listed = harness.client.get(
        "/transactions", params={"account": CHECKING, "status": "unmatched"}
    )
    assert [(r["id"], r["unmatched"]) for r in listed.json()["items"]] == [
        (entered["id"], "hand_entry")
    ]


def test_a_loan_with_no_feed_counts_the_payment_once(harness: FeedHarness) -> None:
    """No report comes, so nothing is ever posted beside the entry."""
    client = harness.client
    harness.use_payload(multi_payload_of([account_of([], account_id="CHK-1", balance="50.00")]))
    connection = harness.connect()
    _map_typed(harness, connection, "CHK-1", CHECKING, "checking")
    resp = client.post("/accounts", json={"name": "Family loan", "type": "loan", "path": LOAN})
    assert resp.status_code == 201, resp.text
    _category(harness)
    entered = _enter(harness)
    harness.sync(connection)
    assert _balance(client, LOAN) == Decimal("100.00")
    assert [r["id"] for r in _rows(client, LOAN)] == [entered["id"]]
    assert client.get(f"/transactions/{entered['id']}").json()["waiting_for_bank"] is False


def _bill(harness: FeedHarness, *, days_ago: int = 0, **over: Any) -> str:
    """A planned 100.00 payment on the loan that nothing enters on its own."""
    resp = harness.client.post(
        "/schedules",
        json={
            "name": "Loan payment",
            "account": LOAN,
            "category": PAYMENT,
            "once": True,
            "autopost_policy": "wait_for_match",
            "dtstart": (today() - timedelta(days=days_ago)).isoformat(),
            "amount": "100.00",
        }
        | over,
    )
    assert resp.status_code == 201, resp.text
    (bill,) = harness.client.get(f"/schedules/{resp.json()['id']}").json()["instances"]
    return str(bill["transaction_id"])


def _payments(harness: FeedHarness) -> tuple[list[Decimal], Decimal]:
    """The payments the loan's page lists, and what spending counts for them."""
    listed = [r for r in _rows(harness.client, LOAN) if r["category_path"] == PAYMENT]
    spent = harness.client.get("/spending/summary", params={"category": PAYMENT}).json()
    return [Decimal(r["amount"]) for r in listed], Decimal(spent["grand_total"])


def _enters(harness: FeedHarness, kind: str) -> str:
    """The id of one 100.00 payment on the loan, not matched to a bank row."""
    client = harness.client
    if kind == "dated_ahead":
        return str(_enter(harness, on=today() + timedelta(days=3))["id"])
    if kind == "planned_bill":
        return _bill(harness)
    if kind == "entered_bill":
        bill = _bill(harness)
        assert client.post(f"/expected/{bill}/enter").json()["status"] == "pending"
        return bill
    entry = str(_enter(harness)["id"])
    if kind == "split":
        lines = [{"category": PAYMENT, "amount": a} for a in ("60.00", "40.00")]
        assert client.put(f"/transactions/{entry}/split", json={"lines": lines}).status_code == 200
    return entry


@pytest.mark.parametrize(
    "kind", ["pending", "split", "dated_ahead", "planned_bill", "entered_bill"]
)
def test_a_payment_there_is_never_posted_by_hand(harness: FeedHarness, kind: str) -> None:
    """Posted, it would no longer be open to the lender's own row, and both
    would count as spending for good (decision 469)."""
    _loan(harness)
    entry = _enters(harness, kind)
    before = harness.client.get(f"/transactions/{entry}").json()["status"]
    posted = harness.client.post(f"/transactions/{entry}/post")
    assert posted.status_code == 422, posted.text
    assert posted.json()["detail"] == due_entries.STAYS_PENDING
    assert harness.client.get(f"/transactions/{entry}").json()["status"] == before


@pytest.mark.parametrize("days_ago", [0, 2])
def test_a_bill_marked_paid_is_not_late_on_the_next_day(
    harness: FeedHarness, pinned_clock: PinnedClock, days_ago: int
) -> None:
    client = harness.client
    connection = _loan(harness)
    bill = _bill(harness, days_ago=days_ago)
    before = {bill} if days_ago else set()
    assert _late_ids(client) == (before, len(before), before)
    assert client.post(f"/expected/{bill}/settle").status_code == 200
    _reports(harness, connection, "-900.00")
    pinned_clock.advance(timedelta(days=1))
    assert _balance(client, LOAN) == Decimal("-900.00")
    assert _late_ids(client) == (set(), 0, set())
    assert client.get(f"/expected/{bill}").json()["late"] is False
    with db.get_sessionmaker().begin() as session:
        late = select(Transaction.id).where(
            Transaction.id == uuid.UUID(bill), hand_entries.late_clause(today())
        )
        assert session.scalar(late) is None
        assert webhooks.emit_late_bills(session) == 0


@pytest.mark.parametrize("amount", [None, "98.50"])
def test_mark_paid_there_enters_the_bill_as_pending(
    harness: FeedHarness, amount: str | None
) -> None:
    client = harness.client
    _loan(harness)
    bill = _bill(harness, days_ago=2)
    body = {"date": today().isoformat()} | ({"amount": amount} if amount else {})
    paid = client.post(f"/expected/{bill}/settle", json=body)
    assert paid.status_code == 200, paid.text
    row = client.get(f"/transactions/{bill}").json()
    assert (row["status"], row["date"]) == ("pending", today().isoformat())
    assert Decimal(row["amount"]) == Decimal(amount or "100.00")
    assert _balance(client, LOAN) == Decimal("-1000.00") + Decimal(amount or "100.00")
    again = client.post(f"/expected/{bill}/settle", json=body)
    assert again.status_code == 409, again.text


def test_mark_paid_there_is_refused_while_a_match_is_proposed(harness: FeedHarness) -> None:
    client = harness.client
    connection = _loan(harness)
    bill = _bill(harness)
    lender = [_lender_row(0, "100.00"), _lender_row(1, "100.00")]
    harness.use_payload(_loan_payload("-800.00", lender))
    harness.sync(connection)
    paid = client.post(f"/expected/{bill}/settle")
    assert paid.status_code == 422, paid.text
    assert paid.json()["detail"]["code"] == "match_proposed"
    assert client.get(f"/transactions/{bill}").json()["status"] == "expected"


def test_a_transfer_from_a_bank_that_sends_its_rows_is_still_found(harness: FeedHarness) -> None:
    client = harness.client
    harness.use_transport(TwoAccounts("-1000.00").transport())
    connection = harness.connect()
    _map_typed(harness, connection, "CHK-1", CHECKING, "checking")
    _map_typed(harness, connection, "LOAN-1", LOAN, "loan")
    harness.sync(connection)
    bill = _bill(harness, category=None, counterparty_account=CHECKING)
    paid = client.post(f"/expected/{bill}/settle")
    assert paid.status_code == 422, paid.text
    assert "has a bank feed" in paid.json()["detail"]


@pytest.mark.parametrize("kind", ["posted", "pending", "bill_same_payee", "bill_other_payee"])
def test_the_lender_s_own_row_after_it_counts_once(harness: FeedHarness, kind: str) -> None:
    """The row carries the payment's category by a rule, so a pair left side
    by side would be spending twice while the balance read right. A bill
    whose payee the row does not name is a question first, as on any
    account: both count until the person answers it."""
    client = harness.client
    connection = _loan(harness)
    category = next(c for c in client.get("/categories").json() if c["path"] == PAYMENT)
    rule = client.post(
        "/rules",
        json={
            "type": "categorize",
            "match_field": "description",
            "match_mode": "contains",
            "match_text": "payment received",
            "category_id": category["id"],
        },
    )
    assert rule.status_code == 201, rule.text
    client.post(f"/rules/{rule.json()['id']}/state", json={"state": "active"})
    if kind == "posted":
        created = _enter(harness, status="posted")
        assert _balance(client, LOAN) == Decimal("-900.00")
    elif kind == "pending":
        entry = _enters(harness, kind)
        assert client.post(f"/transactions/{entry}/post").status_code == 422
    else:
        payee = {"payee": "Payment received"} if kind == "bill_same_payee" else {}
        assert client.post(f"/expected/{_bill(harness, **payee)}/settle").status_code == 200
    harness.use_payload(_loan_payload("-900.00", [_lender_row(0, "100.00")]))
    harness.sync(connection)
    proposed = client.get("/matching/proposed").json()
    assert len(proposed) == (1 if kind == "bill_other_payee" else 0)
    for match in proposed:
        assert client.post(f"/matching/{match['id']}/confirm").status_code == 200
        harness.sync(connection)
    assert _balance(client, LOAN) == Decimal("-900.00")
    assert _payments(harness) == ([Decimal("100.00")], Decimal("-100.00"))
    if kind == "posted":
        assert created["status"] == "pending"
        # Only the opening balance and the lender's payment, no offsetting adjustment.
        assert sorted((r["status"], Decimal(r["amount"])) for r in _rows(client, LOAN)) == [
            ("posted", Decimal("-1000.00")),
            ("posted", Decimal("100.00")),
        ]


def test_a_late_bill_there_finds_a_lender_row_of_another_amount(harness: FeedHarness) -> None:
    client = harness.client
    connection = _loan(harness)
    bill = _bill(harness, days_ago=2)
    harness.use_payload(_loan_payload("-870.00", [_lender_row(1, "130.00")]))
    harness.sync(connection)
    late = client.get(f"/expected/{bill}").json()
    assert (late["attention"], late["connected"]) == ("late_bill", True)
    (found,) = client.get(f"/expected/{bill}/candidates").json()["rows"]
    linked = client.post(f"/expected/{bill}/link", json={"posted_id": found["transaction_id"]})
    assert linked.status_code == 200, linked.text
    assert _balance(client, LOAN) == Decimal("-870.00")
    harness.sync(connection)
    assert _balance(client, LOAN) == Decimal("-870.00")
    assert _payments(harness)[0] == [Decimal("130.00")]


@pytest.mark.parametrize("shape", ["one_sided", "split"])
def test_a_pending_manual_transaction_there_is_edited(harness: FeedHarness, shape: str) -> None:
    """What the register's Edit sends: a split's amount changes in its lines."""
    client = harness.client
    _loan(harness)
    entered = client.post(
        "/transactions",
        json={"account": LOAN, "category": PAYMENT, "amount": "100.00", "status": "pending"}
        | {"date": today().isoformat()},
    ).json()
    url = f"/transactions/{entered['id']}"
    if shape == "split":
        lines = [{"category": PAYMENT, "amount": a} for a in ("60.00", "40.00")]
        split = client.put(f"{url}/split", json={"lines": lines})
        assert split.status_code == 200, split.text
    moved = (today() - timedelta(days=1)).isoformat()
    edited = client.patch(url, json={"date": moved, "memo": "check 12"})
    assert edited.status_code == 200, edited.text
    assert (edited.json()["date"], edited.json()["memo"]) == (moved, "check 12")
    amount = client.patch(url, json={"amount": "90.00", "account": LOAN})
    assert amount.status_code == (200 if shape == "one_sided" else 422), amount.text
