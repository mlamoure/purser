"""Recorded loan allocations use the amounts captured on entry (#1292)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, event

from purser import assets, loans
from purser.core import loans as core_loans
from purser.core.budgets import add_months
from tests.conftest import ADMIN_SETUP, PinnedClock, reset_db, today
from tests.test_feed import FeedHarness, _map_typed
from tests.test_feed import feed_env as feed_env
from tests.test_feed import harness as harness
from tests.test_loan_ledger import CHECKING, LOAN, TwoAccounts, _balance, _lender_row
from tests.test_loans import CASH, DEBT, ESCROW, INTEREST, _account, _terms, _value
from tests.test_schedule_lines import (
    UNCATEGORIZED,
    _feed,
    _head,
    _lines_of,
    _match,
    _postings,
    _session,
    _split_cards,
    _zero_sum,
)

D = Decimal
INSURANCE = "expenses.example_insurance"
PAYEE = "Example loan payment"


def _set_terms(client: TestClient, loan: str, category: str, **changes: str) -> dict:
    started = add_months(today(), -1)
    body = _terms(started, interest_category_id=category) | {
        "annual_rate": "12",
        "original_amount": "100000",
        **changes,
    }
    response = client.put(f"/accounts/{loan}/loan-terms", json=body)
    assert response.is_success, response.text
    return body


@pytest.fixture
def mortgage(admin_client: TestClient, pinned_clock: PinnedClock) -> tuple[str, str]:
    pinned_clock.set(datetime(2026, 3, 10, 12, tzinfo=UTC))
    return _seed(admin_client)


def _seed(client: TestClient, **terms: str) -> tuple[str, str]:
    loan = _account(client, "loan", DEBT)
    interest = _account(client, "category_expense", INTEREST)
    _account(client, "category_expense", ESCROW)
    _account(client, "category_expense", INSURANCE)
    _account(client, "category_expense", UNCATEGORIZED)
    _account(client, "checking", CASH)
    _value(client, loan, add_months(today(), -1), "-100000")
    _set_terms(client, loan, interest, **terms)
    return loan, interest


def _template(
    *, loan: str = DEBT, principal: str = "-1200", interest: str = "-300", extras: bool = True
) -> list[dict[str, Any]]:
    pair: list[dict[str, Any]] = [
        {"category": f"[{loan}]", "amount": principal, "from_loan_terms": True},
        {"category": INTEREST, "amount": interest, "from_loan_terms": True},
    ]
    return pair + (
        [{"category": ESCROW, "amount": "-200"}, {"category": INSURANCE, "amount": "-25"}]
        if extras
        else []
    )


def _schedule(client: TestClient, **fields: Any) -> str:
    response = client.post(
        "/schedules",
        json={
            "account": CASH,
            "category": ESCROW,
            "payee": PAYEE,
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "autopost_policy": "wait_for_match",
            "lines": _template(),
            **fields,
        },
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def test_a_loan_payment_keeps_its_difference_on_the_interest_line(
    admin_client: TestClient, mortgage: tuple[str, str]
) -> None:
    """A new split schedule leaves a difference uncategorized; a loan payment
    does not, even when another category line is larger (decision 492)."""
    lines = [*_template(interest="-100", extras=False), {"category": ESCROW, "amount": "-400"}]
    schedule = _schedule(admin_client, lines=lines)
    detail = admin_client.get(f"/schedules/{schedule}").json()
    assert (detail["on_difference"], detail["difference_target"]) == ("line", INTEREST)
    bank = _pay("-1703")
    _match(admin_client, _slot(admin_client, schedule), bank)
    assert (INTEREST, D("-103.00")) in _lines_of(admin_client, bank)


def _slot(client: TestClient, rule: str, *, on: date | None = None) -> str:
    slots = client.get(f"/schedules/{rule}").json()["instances"]
    (slot,) = [item for item in slots if item["date"] == (on or today()).isoformat()]
    return str(slot["transaction_id"])


def _enter(client: TestClient, tx: str) -> None:
    entered = client.post(f"/expected/{tx}/enter")
    assert entered.is_success, entered.text


def _pay(amount: str = "-1725", *, account: str = CASH, status: str = "posted") -> str:
    return _feed(amount, account=account, status=status, payee=PAYEE)


def _assert_lines(client: TestClient, bank: str, **expected: str) -> None:
    assert _lines_of(client, bank) == [(target, D(amount)) for target, amount in expected.items()]


def test_captured_monthly_payment_uses_the_dated_register_and_stays_fixed(
    admin_client: TestClient, mortgage: tuple[str, str], pinned_clock: PinnedClock
) -> None:
    client = admin_client
    loan, category = mortgage
    rule = _schedule(client)
    first_day = today()
    first = _slot(client, rule)
    _enter(client, first)
    # Entered, the occurrence is the split of its captured lines (decision 308).
    _assert_lines(
        client, first, **{f"[{DEBT}]": "-500", INTEREST: "-1000", ESCROW: "-200", INSURANCE: "-25"}
    )
    # A later balance/rule edit does not change the captured lines. The
    # entered payment is in the loan's register, so the next installment the
    # payoff reads is the edited template's 1100 + 300.
    _value(client, loan, first_day, "-1000")
    response = client.patch(f"/schedules/{rule}", json={"lines": _template(principal="-1100")})
    assert response.is_success, response.text
    _assert_lines(
        client, first, **{f"[{DEBT}]": "-500", INTEREST: "-1000", ESCROW: "-200", INSURANCE: "-25"}
    )
    assert D(client.get(f"/accounts/{loan}/payoff").json()["scheduled_payment"]) == D("1400")
    response = client.patch(f"/schedules/{rule}", json={"lines": _template()})
    assert response.is_success, response.text
    bank = _pay()
    _match(client, first, bank)
    _assert_lines(
        client, bank, **{f"[{DEBT}]": "-500", INTEREST: "-1000", ESCROW: "-200", INSURANCE: "-25"}
    )
    # Undo the synthetic balance change before the second period.
    _value(client, loan, first_day, "1000")
    second_day = add_months(first_day, 1).replace(day=first_day.day)
    pinned_clock.set(datetime(second_day.year, second_day.month, second_day.day, 12, tzinfo=UTC))
    second = _slot(client, rule)
    _enter(client, second)
    bank = _pay()
    _match(client, second, bank)
    with _session() as session:
        data = loans.load_terms(session, UUID(loan))
        assert data is not None and str(data.interest_category_id) == category
        charge = core_loans.interest_for_payment(
            data.terms,
            data.rates,
            balance_owed=D("99500"),
            previous_on=first_day,
            payment_on=second_day,
        )
    assert charge == D("995")
    _assert_lines(
        client, bank, **{f"[{DEBT}]": "-505", INTEREST: "-995", ESCROW: "-200", INSURANCE: "-25"}
    )
    assert _balance(client, DEBT) == D("-98995")
    _zero_sum()


@pytest.mark.parametrize("entry", ["planned", "automatic", "mark_paid", "late_bill"])
def test_capture_boundaries(
    admin_client: TestClient, mortgage: tuple[str, str], entry: str
) -> None:
    client = admin_client
    schedule = _schedule(
        client, autopost_policy="auto_post" if entry == "automatic" else "wait_for_match"
    )
    occurrence = _slot(client, schedule)
    if entry in ("mark_paid", "late_bill"):
        path = (
            f"/transactions/{occurrence}/post"
            if entry == "mark_paid"
            else f"/expected/{occurrence}/settle"
        )
        response = client.post(path)
        assert response.is_success, response.text
        # Posting a planned occurrence enters it first, capturing the
        # allocation, and posts its split (decision 308, amending 301).
        row = client.get(f"/transactions/{occurrence}").json()
        assert row["status"] == "posted"
        _assert_lines(
            client,
            occurrence,
            **{f"[{DEBT}]": "-500", INTEREST: "-1000", ESCROW: "-200", INSURANCE: "-25"},
        )
        assert _balance(client, DEBT) == D("-99500")
    else:
        bank = _pay()
        _match(client, occurrence, bank)
        principal, interest = ("-500", "-1000") if entry == "automatic" else ("-1200", "-300")
        _assert_lines(
            client,
            bank,
            **{f"[{DEBT}]": principal, INTEREST: interest, ESCROW: "-200", INSURANCE: "-25"},
        )


@pytest.mark.parametrize("change", ["delete", "category", "rate"])
def test_terms_changes_apply_to_new_captures_only(
    admin_client: TestClient, mortgage: tuple[str, str], change: str
) -> None:
    client = admin_client
    loan, interest = mortgage
    rule = _schedule(client)
    next_day = add_months(today(), 1).replace(day=today().day)
    first = _slot(client, rule)
    _enter(client, first)
    if change == "delete":
        result = client.delete(f"/accounts/{loan}/loan-terms")
        assert result.is_success, result.text
    elif change == "category":
        different = _account(client, "category_expense", "expenses.other_interest")
        _set_terms(client, loan, different)
    else:
        _set_terms(client, loan, interest, annual_rate="6")
    second = _slot(client, rule, on=next_day)
    _enter(client, second)
    bank = _pay()
    _match(client, first, bank)
    assert dict(_lines_of(client, bank))[INTEREST] == D("-1000")
    bank = _pay()
    _match(client, second, bank)
    # The first entry's principal is in the loan's register from entry
    # (decision 308), so the second capture reads 99500.00 owed.
    assert dict(_lines_of(client, bank))[INTEREST] == D("-497.50" if change == "rate" else "-300")


def test_daily_capture_looks_back_from_moved_date_and_applies_rate_change(
    admin_client: TestClient, mortgage: tuple[str, str]
) -> None:
    client = admin_client
    loan, interest = mortgage
    _set_terms(client, loan, interest, interest_method="daily_simple")
    future = add_months(today(), 1).replace(day=today().day)
    changed_on = future + timedelta(days=5)
    result = client.post(
        f"/accounts/{loan}/loan-terms/rates",
        json={"effective_on": changed_on.isoformat(), "annual_rate": "24"},
    )
    assert result.is_success, result.text
    rule = _schedule(client)
    occurrence = _slot(client, rule)
    moved = future + timedelta(days=10)
    response = client.patch(
        f"/transactions/{occurrence}", json={"date": moved.isoformat(), "amount": "-1730"}
    )
    assert response.is_success, response.text
    _enter(client, occurrence)
    bank = _pay("-1730")
    _match(client, occurrence, bank)
    # 5 days at 12% and 5 at 24% costs 493.15. The existing difference rule
    # puts the additional 5.00 on the largest category, interest.
    _assert_lines(
        client,
        bank,
        **{f"[{DEBT}]": "-1006.85", INTEREST: "-498.15", ESCROW: "-200", INSURANCE: "-25"},
    )


@pytest.mark.parametrize(
    ("apr", "payment", "debit", "option", "expected"),
    [
        ("0", "1500", "-1500", "line", {f"[{DEBT}]": "-1500"}),
        # The zero interest line is not written, but the captured template
        # still places the difference on it, as line would (308, 301).
        ("0", "1500", "-1505", "line", {f"[{DEBT}]": "-1500", INTEREST: "-5"}),
        ("12", "1000", "-1000", "ask", {}),
        ("12", "1000", "-1005", "ask", {}),
        ("12", "1500", "-1505", "category", {f"[{DEBT}]": "-500", INTEREST: "-1000", ESCROW: "-5"}),
        ("12", "750", "-750", "line", {f"[{DEBT}]": "250", INTEREST: "-1000"}),
        ("12", "102000", "-102000", "line", {f"[{DEBT}]": "-101000", INTEREST: "-1000"}),
    ],
)
def test_zero_and_signed_allocations(
    admin_client: TestClient,
    mortgage: tuple[str, str],
    apr: str,
    payment: str,
    debit: str,
    option: str,
    expected: dict[str, str],
) -> None:
    client = admin_client
    loan, category = mortgage
    _set_terms(client, loan, category, annual_rate=apr)
    lines = _template(principal=str(1 - D(payment)), interest="-1", extras=False)
    if option == "line":
        lines[1]["takes_difference"] = True
    schedule = _schedule(
        client,
        lines=lines,
        on_difference=option,
        difference_target=ESCROW if option == "category" else None,
        category=INTEREST,
    )
    occurrence = _slot(client, schedule)
    _enter(client, occurrence)
    if payment == "1000":
        assert D(client.get(f"/accounts/{loan}/payoff").json()["scheduled_payment"]) == D(payment)
    bank = _pay(debit)
    match = _match(client, occurrence, bank)
    _assert_lines(client, bank, **expected)
    if option == "ask":
        # All interest: the entry is flat in the interest category, so its
        # bank row takes that category whatever the amount (decision 308).
        assert _split_cards(client) == []
        assert client.get(f"/transactions/{_head(bank)}").json()["category_path"] == INTEREST
        paid = client.get(f"/accounts/{loan}/payoff").json()["interest_paid_ytd"]
        assert D(paid) == -D(debit)
    result = client.post(f"/matching/{match}/unmatch")
    assert result.is_success, result.text
    row = client.get(f"/transactions/{_head(bank)}").json()
    assert row["category_path"] == UNCATEGORIZED
    _zero_sum()


def test_marks_round_trip_and_can_be_removed_by_copy(
    admin_client: TestClient, mortgage: tuple[str, str]
) -> None:
    client = admin_client
    ordinary = [
        {key: value for key, value in line.items() if key != "from_loan_terms"}
        for line in _template()
    ]
    rule = _schedule(client, lines=ordinary)
    url = f"/schedules/{rule}"
    invalid = client.patch(url, json={"lines": [_template()[0], ordinary[1]]})
    assert invalid.status_code == 422
    result = client.patch(url, json={"lines": _template()})
    assert result.is_success, result.text
    assert [line["from_loan_terms"] for line in client.get(url).json()["lines"]] == [
        True,
        True,
        False,
        False,
    ]
    bank = _pay()
    assert client.put(f"/transactions/{bank}/split", json={"lines": _template()}).status_code == 422
    result = client.put(f"/transactions/{bank}/split", json={"lines": ordinary})
    assert result.is_success, result.text
    copied = client.patch(url, json={"lines_from": result.json()["transaction_id"]})
    assert copied.is_success, copied.text
    assert not any(line["from_loan_terms"] for line in copied.json()["lines"])


@pytest.mark.parametrize("lender_first", [False, True])
def test_existing_lender_backing_and_sync(harness: FeedHarness, lender_first: bool) -> None:
    client = harness.client
    bridge = TwoAccounts("-100000")
    harness.use_transport(bridge.transport())
    connection = harness.connect()
    _map_typed(harness, connection, "CHK-1", CHECKING, "checking")
    _map_typed(harness, connection, "LOAN-1", LOAN, "loan")
    harness.sync(connection)
    loan = next(row["id"] for row in client.get("/accounts").json() if row["path"] == LOAN)
    category = _account(client, "category_expense", INTEREST)
    _account(client, "category_expense", ESCROW)
    _set_terms(client, loan, category)
    schedule = _schedule(client, account=CHECKING, lines=_template(loan=LOAN, extras=False))
    _enter(client, _slot(client, schedule))

    receipt = _lender_row(0, "500")
    debit = _lender_row(0, "-1500") | {"description": PAYEE}
    bridge.balance = "-99500"
    if lender_first:
        bridge.loan = [receipt]
    else:
        bridge.checking = [debit]
    harness.sync(connection)
    bridge.loan, bridge.checking = [receipt], [debit]
    harness.sync(connection)
    # The entered occurrence's loan line waits from entry (decision 308), so
    # the lender's row settles it in either order, with no card to decide.
    assert client.get("/suggestions", params={"kind": "split_backing"}).json() == []
    assert _balance(client, LOAN) == D("-99500")
    assert D(client.get(f"/accounts/{loan}/payoff").json()["interest_paid_ytd"]) == D("1000")
    harness.sync(connection)
    assert _balance(client, LOAN) == D("-99500")
    assert D(client.get(f"/accounts/{loan}/payoff").json()["interest_paid_ytd"]) == D("1000")
    _zero_sum()


def test_capture_reads_live_balance_and_rates_together(mortgage: tuple[str, str]) -> None:
    loan, _ = mortgage
    with _session() as session:
        assets.record_value_change(
            session, account_ref=DEBT, as_of=today(), amount=D("1000"), token=None
        )
        session.flush()
        statements: list[str] = []

        def record(_conn, _cursor, statement, _parameters, _context, _many):
            statements.append(statement)

        binding = session.connection()
        event.listen(binding, "before_cursor_execute", record)
        try:
            inputs = loans.capture_inputs(session, UUID(loan), on=today())
        finally:
            event.remove(binding, "before_cursor_execute", record)
        assert inputs is not None and inputs[1] == D("99000")
        assert inputs[0].rates[0].annual_rate == D("12")
        assert len(statements) == 1 and all(
            table in statements[0] for table in ("postings", "loan_terms", "loan_rates")
        )


@settings(
    max_examples=8, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(cents=st.integers(min_value=-1000, max_value=1000))
def test_marked_lines_conserve_the_cash_leg_and_undo(
    client: TestClient, migrated_engine: Engine, cents: int
) -> None:
    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).is_success
    _seed(client)
    schedule = _schedule(client, difference_target=ESCROW)
    occurrence = _slot(client, schedule)
    _enter(client, occurrence)
    amount = D("-1725") + D(cents) / 100
    bank = _pay(str(amount))
    before = _postings(bank)
    match = _match(client, occurrence, bank)
    assert sum(value for _, value in _lines_of(client, bank)) == amount
    _zero_sum()
    assert client.post(f"/matching/{match}/unmatch").is_success
    assert _postings(bank) == before
    reopened = [
        item
        for item in client.get("/schedules/" + schedule).json()["instances"]
        if item["date"] == today().isoformat()
    ]
    assert len(reopened) == 1
    _zero_sum()


def test_carry_and_reopen_keep_the_capture(
    admin_client: TestClient, mortgage: tuple[str, str]
) -> None:
    from purser.feed import reconcile
    from purser.models import Transaction

    client = admin_client
    loan, category = mortgage
    rule = _schedule(client)
    occurrence = _slot(client, rule)
    _enter(client, occurrence)
    pending = _pay(status="pending")
    match = _match(client, occurrence, pending)
    _set_terms(client, loan, category, annual_rate="6")
    posted = _pay()
    with _session() as session:
        old = session.get_one(Transaction, UUID(pending))
        new = session.get_one(Transaction, UUID(posted))
        reconcile.void_pending(session, old, successor=new)
        session.commit()
    assert dict(_lines_of(client, posted))[INTEREST] == D("-1000")
    restored = client.post(f"/matching/{match}/unmatch")
    assert restored.is_success, restored.text
    assert _lines_of(client, posted) == []
    _match(client, restored.json()["recreated_expected_id"], _head(posted))
    assert dict(_lines_of(client, posted))[INTEREST] == D("-1000")
    _zero_sum()


@pytest.mark.parametrize("by_agent", [False, True])
def test_person_and_agent_categories_take_precedence(
    admin_client: TestClient, mortgage: tuple[str, str], by_agent: bool
) -> None:
    client = admin_client
    loan, _ = mortgage
    rule = _schedule(client)
    occurrence = _slot(client, rule)
    _enter(client, occurrence)
    bank = _pay()
    headers = {}
    if by_agent:
        token = client.post("/tokens", json={"name": "example-agent", "scopes": ["write"]})
        assert token.is_success, token.text
        headers = {"Authorization": "Bearer " + token.json()["token"]}
    chosen = client.patch(f"/transactions/{bank}", json={"category": INSURANCE}, headers=headers)
    assert chosen.is_success, chosen.text
    _match(client, occurrence, _head(bank))
    row = client.get(f"/transactions/{_head(bank)}").json()
    assert row["category_path"] == INSURANCE and row["split"] is None
    assert D(client.get(f"/accounts/{loan}/payoff").json()["interest_paid_ytd"]) == 0


def test_agent_sets_and_reads_marks(
    admin_client: TestClient, mortgage: tuple[str, str], migrated_engine: Engine
) -> None:
    from tests.test_mcp import LiveServer, _mcp_call

    client = admin_client
    schedule = _schedule(client)
    token = client.post("/tokens", json={"name": "example-agent", "scopes": ["read", "write"]})
    assert token.is_success, token.text
    server = LiveServer()
    server.start()
    try:
        _, listed = _mcp_call(
            server.url,
            token.json()["token"],
            [
                ("update_schedule", {"schedule_id": schedule, "lines": _template()}),
                ("list_schedules", {}),
            ],
        )
    finally:
        server.stop()
    items = listed["result"] if isinstance(listed, dict) else listed
    (item,) = items
    assert [line["from_loan_terms"] for line in item["lines"]] == [True, True, False, False]


@pytest.mark.parametrize("entered", [False, True])
def test_payoff_keeps_the_marked_pair_after_interest_category_changes(
    admin_client: TestClient, mortgage: tuple[str, str], entered: bool
) -> None:
    client = admin_client
    loan, _ = mortgage
    schedule = _schedule(client)
    if entered:
        _enter(client, _slot(client, schedule))
    different = _account(client, "category_expense", "expenses.other_interest")
    _set_terms(client, loan, different)
    payoff = client.get(f"/accounts/{loan}/payoff").json()
    assert D(payoff["scheduled_payment"]) == D("1500")


def test_busy_planned_split_can_be_accepted_after_the_lock_clears(
    admin_client: TestClient, mortgage: tuple[str, str], migrated_engine: Engine
) -> None:
    """A planned occurrence's template split takes the loan account without
    waiting and asks when it is busy. An entered occurrence is already a
    split, whose match takes its accounts first as any split entry's does
    (decision 308), so it never asks for this reason."""
    from sqlalchemy import text

    client = admin_client
    loan, category = mortgage
    _set_terms(client, loan, category, annual_rate="0")
    schedule = _schedule(client, lines=_template(extras=False))
    occurrence = _slot(client, schedule)
    bank = _pay("-1500")
    with migrated_engine.connect() as lock:
        lock.execute(text("SELECT id FROM accounts WHERE id = :id FOR NO KEY UPDATE"), {"id": loan})
        match = _match(client, occurrence, bank)
        assert _lines_of(client, bank) == []
    (card,) = _split_cards(client)
    assert len(card["draft"]["lines"]) == 2
    accepted = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
    assert accepted.is_success, accepted.text
    _assert_lines(client, bank, **{f"[{DEBT}]": "-1200", INTEREST: "-300"})
    assert _balance(client, DEBT) == D("-98800")
    assert client.post(f"/matching/{match}/unmatch").is_success
    _assert_lines(client, bank, **{f"[{DEBT}]": "-1200", INTEREST: "-300"})
    _zero_sum()


def test_write_only_receipts_do_not_disclose_calculated_lines(
    admin_client: TestClient, mortgage: tuple[str, str]
) -> None:
    client = admin_client
    loan, _ = mortgage
    planned = _schedule(client, on_difference="ask")
    occurrence = _slot(client, planned)
    # Planned: its template asks about the bank row (an entered split would
    # take the difference on the schedule's category instead, decision 308).
    bank = _pay("-1730")
    match = _match(client, occurrence, bank)
    (card,) = _split_cards(client)
    token = client.post("/tokens", json={"name": "example-writer", "scopes": ["write"]})
    assert token.is_success, token.text
    headers = {"Authorization": "Bearer " + token.json()["token"]}
    card_path = f"/suggestions/{card['id']}"
    assert client.get(card_path, headers=headers).status_code == 403
    assert client.get(f"/accounts/{loan}/payoff", headers=headers).status_code == 403
    snoozed = client.post(
        card_path + "/decide?withhold=amount", headers=headers, json={"decision": "snooze"}
    )
    assert snoozed.status_code == 204 and not snoozed.content
    assert client.post(f"/matching/{match}/unmatch").is_success
    other = _pay()
    reopened = _slot(client, planned)
    _enter(client, reopened)
    _match(client, reopened, other)
    assert dict(_lines_of(client, other))[f"[{DEBT}]"] == D("-500")
    changed = client.patch(
        f"/transactions/{_head(other)}", headers=headers, json={"payee": "Example note"}
    )
    assert changed.status_code == 204 and not changed.content
    row = client.get(f"/transactions/{_head(other)}").json()
    assert row["payee"] == "Example note"
    assert dict(_lines_of(client, other))[f"[{DEBT}]"] == D("-500")


@pytest.mark.parametrize(
    ("paid", "april_owed", "may_owed"),
    [("1000", "100000", "99500"), ("750", "100250", "99752.50")],
)
def test_booked_payment_clears_accrued_interest_without_positive_principal(
    admin_client: TestClient,
    mortgage: tuple[str, str],
    pinned_clock: PinnedClock,
    paid: str,
    april_owed: str,
    may_owed: str,
) -> None:
    client = admin_client
    loan, category = mortgage
    as_of = today()
    next_due = add_months(as_of, 1).replace(day=as_of.day)
    second_due = add_months(as_of, 2).replace(day=as_of.day)
    _set_terms(client, loan, category, first_payment_on=next_due.isoformat())
    rule = _schedule(
        client,
        dtstart=next_due.isoformat(),
        lines=_template(principal=str(1 - D(paid)), interest="-1", extras=False),
    )
    installment = _slot(client, rule, on=next_due)
    _enter(client, installment)
    assert client.patch(f"/schedules/{rule}", json={"lines": _template(extras=False)}).is_success
    pinned_clock.set(datetime(next_due.year, next_due.month, next_due.day, 12, tzinfo=UTC))
    bank = _pay(str(-D(paid)))
    pinned_clock.set(datetime(as_of.year, as_of.month, as_of.day, 12, tzinfo=UTC))
    match = _match(client, installment, bank)
    with _session() as session:
        from purser.models import Account

        projections = loans.payment_projections(
            session, session.get_one(Account, UUID(loan)), as_of=as_of
        )
        assert projections is not None
        steps = {step.date: step for step in projections.scheduled.steps}
        assert steps[next_due].balance_owed == D(april_owed)
        assert steps[next_due].interest == D("1000")
        assert steps[second_due].balance_owed == D(may_owed)
    assert client.post(f"/matching/{match}/unmatch").is_success
    assert _lines_of(client, bank) == []


def test_write_only_tokens_cannot_preview_loan_split_details(
    admin_client: TestClient, mortgage: tuple[str, str], migrated_engine: Engine
) -> None:
    from tests.test_mcp import LiveServer, _mcp_call

    client = admin_client
    rule = _schedule(client)
    occurrence = _slot(client, rule)
    _enter(client, occurrence)
    bank = _pay()
    _match(client, occurrence, bank)
    head = _head(bank)
    entries = [{"transaction_id": head}]
    token = client.post("/tokens", json={"name": "example-writer", "scopes": ["write"]})
    assert token.is_success, token.text
    bearer = token.json()["token"]
    headers = {"Authorization": "Bearer " + bearer}
    edit = client.post(
        f"/transactions/{head}/edit-preview", headers=headers, json={"payee": "Example note"}
    )
    assert edit.status_code == 403
    rest_preview = client.post(
        "/merges/keep", headers=headers, json={"entries": entries, "dry_run": True}
    )
    assert rest_preview.status_code == 403
    rest_receipt = client.post("/merges/keep", headers=headers, json={"entries": entries})
    assert rest_receipt.status_code == 204 and not rest_receipt.content
    undo_url = rest_receipt.headers["Location"]
    assert client.get(undo_url).json()["amount"] == "500.0000"
    assert client.delete(undo_url, headers=headers).status_code == 204
    server = LiveServer()
    server.start()
    try:
        preview, receipt = _mcp_call(
            server.url,
            bearer,
            [
                ("keep_split_entries", {"entries": entries, "dry_run": True}),
                ("keep_split_entries", {"entries": entries}),
            ],
        )
    finally:
        server.stop()
    assert "requires read scope" in preview["error"]
    assert set(receipt) == {"merge_id", "unmerged"}
    assert D(client.get(f"/merges/{receipt['merge_id']}").json()["amount"]) == D("500")
