"""Loan settings and projections use the real synthetic ledger."""

from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from time import perf_counter

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import text

from purser import db, ledger
from purser.core.budgets import add_months
from purser.core.ledger import Origin, Status
from tests.conftest import PinnedClock, today
from tests.test_feed import FeedHarness
from tests.test_feed import feed_env as feed_env
from tests.test_feed import harness as harness
from tests.test_loan_ledger import LOAN, _balance, _connect_loan, _lender_row, _loan_payload, _rows

D = Decimal
DEBT = "liabilities.example_debt"
CASH = "assets.example_cash"
INTEREST = "expenses.example_interest"
ESCROW = "expenses.example_escrow"


def _account(client: TestClient, kind: str, path: str) -> str:
    route = "/categories" if kind.startswith("category") else "/accounts"
    result = client.post(route, json={"type": kind, "path": path, "name": path.split(".")[-1]})
    assert result.status_code == 201, result.text
    return result.json()["id"]


def _terms(started: date, **options) -> dict:
    return dict(
        started_on=started.isoformat(),
        term_months=360,
        original_amount="450000",
        annual_rate="6.375",
        **options,
    )


def _value(client: TestClient, account: str, on: date, amount: str) -> None:
    response = client.post(
        f"/accounts/{account}/value-changes", json={"as_of": on.isoformat(), "amount": amount}
    )
    assert response.is_success, response.text


def _category_payment(client: TestClient, on: date, amount: D, category: str = INTEREST) -> str:
    response = client.post(
        "/transactions",
        json={
            "account": CASH,
            "category": category,
            "amount": str(-amount),
            "date": on.isoformat(),
            "status": "posted",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _timed_payoff(client: TestClient, url: str, params: dict[str, str]) -> tuple[Response, float]:
    """The payoff and the shortest of three reads: a pause of the machine or of a
    long test process lands on one read, a slow payoff on all of them."""
    durations = []
    for _ in range(3):
        begin = perf_counter()
        response = client.get(url, params=params)
        durations.append(perf_counter() - begin)
    return response, min(durations)


def test_payoff_tracks_the_dedicated_category_and_approved_comparisons(
    admin_client: TestClient,
    pinned_clock: PinnedClock,
) -> None:
    pinned_clock.set(datetime(2026, 12, 12, 12, tzinfo=UTC))
    client = admin_client
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    category = _account(client, "category_expense", INTEREST)
    started = date(2023, 3, 24)
    first = date(2023, 5, 1)
    owed = D("450000")
    _value(client, loan, started, "-450000")
    for i in range(44):
        interest = (owed * D(".06375") / 12).quantize(D(".01"), rounding=ROUND_HALF_UP)
        installment = D("2807.41") + (D("300") if i >= 20 else D(0))
        principal = installment - interest
        owed -= principal
        due = add_months(first, i)
        if i < 12:
            # The imported balance can predate the tracked interest.
            _value(client, loan, due, str(principal))
        else:
            # The first interest was imported years after origination, and
            # posted late for the installment it paid.
            posted = due + timedelta(days=13) if i == 12 else due
            tx = _category_payment(client, posted, installment)
            split = client.put(
                f"/transactions/{tx}/split",
                json={
                    "lines": [
                        {"category": f"[{DEBT}]", "amount": str(-principal)},
                        {"category": INTEREST, "amount": str(-interest)},
                    ]
                },
            )
            assert split.is_success, split.text
    assert owed == D("421744.72")
    root = f"/accounts/{loan}"
    saved = client.put(
        root + "/loan-terms",
        json=_terms(
            started,
            kind="mortgage",
            first_payment_on=first.isoformat(),
            interest_category_id=category,
        ),
    )
    assert saved.status_code == 200, saved.text
    assert D(saved.json()["initial_required_payment"]) == D("2807.41")
    schedule = client.post(
        "/schedules",
        json={
            "account": CASH,
            "counterparty_account": DEBT,
            "amount": "-3107.41",
            "rrule": "FREQ=MONTHLY",
            "dtstart": "2027-01-01",
        },
    )
    assert schedule.status_code == 201, schedule.text
    result, duration = _timed_payoff(
        client, root + "/payoff", {"once_amount": "10000", "once_on": "2027-03-01"}
    )
    assert duration < 1, f"payoff took {duration:.3f}s"
    assert result.status_code == 200, result.text
    payoff = result.json()
    assert payoff["projected_payoff_on"] == "2047-01-01"
    assert payoff["original_payoff_on"] == "2053-05-01"
    assert payoff["next_due_on"] == "2027-01-01"
    assert D(payoff["scheduled_payment"]) == D("3107.41")
    assert D(payoff["interest_paid_to_date"]) == D("102470.76")
    assert D(payoff["interest_paid_ytd"]) == D("27236.71")
    assert D(payoff["interest_still_to_pay"]) == D("326969.99")
    assert D(payoff["lifetime_interest_saved"]) == D("131000")
    assert payoff["curves"]["required"]["projected_payoff_on"] == "2052-02-01"
    assert D(payoff["curves"]["required"]["interest_still_to_pay"]) == D("425946.19")
    assert payoff["curves"]["what_if"]["projected_payoff_on"] == "2046-02-01"
    assert D(payoff["curves"]["what_if"]["interest_still_to_pay"]) == D("302622.45")
    paid = D(payoff["interest_paid_to_date"])
    assert payoff["history"][-1]["date"] == payoff["as_of"]
    assert D(payoff["history"][-1]["cumulative_interest"]) == paid
    # The Original schedule runs from the loan's start, so its interest climbs
    # from nothing to its lifetime interest (decision 350).
    original = payoff["curves"]["original"]
    assert original["points"][0]["date"] == payoff["started_on"]
    assert D(original["points"][0]["cumulative_interest"]) == 0
    assert original["points"][-1]["date"] == payoff["original_payoff_on"]
    lifetime = D(original["interest_still_to_pay"])
    assert lifetime > paid
    assert D(original["points"][-1]["cumulative_interest"]) == lifetime
    climbing = [D(p["cumulative_interest"]) for p in original["points"]]
    assert climbing == sorted(climbing)
    for key in ("required", "scheduled", "what_if"):
        curve = payoff["curves"][key]
        opening, closing = curve["points"][0], curve["points"][-1]
        assert opening["date"] == payoff["as_of"]
        assert D(opening["cumulative_interest"]) == paid
        assert closing["date"] == curve["projected_payoff_on"]
        assert D(closing["cumulative_interest"]) == paid + D(curve["interest_still_to_pay"])
        january = next(p for p in curve["points"] if p["date"] == "2027-01-31")
        assert D(january["cumulative_interest"]) == paid + D("2240.52")
    assert D(payoff["history"][-1]["balance_owed"]) == owed
    assert client.get(root + "/payoff").json()["what_if"] is None
    # An independent category-only posting counts under decision 298.
    tx = _category_payment(client, today(), D(5))
    increased = client.get(root + "/payoff").json()
    assert D(increased["interest_paid_ytd"]) == D("27241.71")
    assert client.post(f"/transactions/{tx}/void", json={"note": "Removed example"}).is_success
    assert D(client.get(root + "/payoff").json()["interest_paid_ytd"]) == D("27236.71")


def test_split_schedule_excludes_escrow_and_keeps_entry_amounts(admin_client: TestClient) -> None:
    client = admin_client
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    category = _account(client, "category_expense", INTEREST)
    _account(client, "category_expense", ESCROW)
    root = f"/accounts/{loan}"
    started = today() - timedelta(days=10)
    _value(client, loan, started, "-450000")
    assert client.put(
        root + "/loan-terms", json=_terms(started, interest_category_id=category)
    ).is_success
    initial = client.get(root + "/payoff").json()
    assert not initial["has_payment_schedule"]
    assert initial["curves"]["scheduled"] == initial["curves"]["required"]
    response = client.post(
        "/schedules",
        json={
            "account": CASH,
            "category": INTEREST,
            "amount": "-3300.00",
            "memo": "Example payment split",
            "rrule": "FREQ=MONTHLY",
            "dtstart": (today() + timedelta(days=1)).isoformat(),
            "lines": [
                {"category": f"[{DEBT}]", "amount": "-900"},
                {"category": INTEREST, "amount": "-2100"},
                {"category": ESCROW, "amount": "-300"},
            ],
        },
    )
    assert response.status_code == 201, response.text
    payoff = client.get(root + "/payoff").json()
    assert payoff["has_payment_schedule"]
    assert D(payoff["scheduled_payment"]) == D("3000")

    schedule = f"/schedules/{response.json()['id']}"
    first = min(client.get(schedule).json()["instances"], key=lambda entry: entry["date"])
    entered = client.post(f"/expected/{first['transaction_id']}/enter")
    assert entered.is_success, entered.text
    edited = client.patch(
        schedule,
        json={
            "lines": [
                {"category": f"[{DEBT}]", "amount": "-600"},
                {"category": INTEREST, "amount": "-2100"},
                {"category": ESCROW, "amount": "-600"},
            ]
        },
    )
    assert edited.is_success, edited.text
    # The entered occurrence is a split in the loan's register (decision
    # 308) and keeps its entry amounts; the next installment is the edited
    # template's 600 + 2100.
    lines = client.get(f"/transactions/{first['transaction_id']}").json()["split"]["lines"]
    assert [(line["target"], D(line["amount"])) for line in lines] == [
        (f"[{DEBT}]", D("-900")),
        (INTEREST, D("-2100")),
        (ESCROW, D("-300")),
    ]
    assert D(client.get(root + "/payoff").json()["scheduled_payment"]) == D("2700")


def test_future_booked_payment_is_excluded_from_today(admin_client: TestClient) -> None:
    client = admin_client
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    started = today() - timedelta(days=1)
    due = today() + timedelta(days=8)
    _value(client, loan, started, "-1000")
    root = f"/accounts/{loan}"
    request = _terms(started, first_payment_on=due.isoformat(), required_payment="500")
    request["annual_rate"] = "0"
    assert client.put(root + "/loan-terms", json=request).is_success
    _monthly_transfer(client, due)
    transfer = client.post(
        "/transactions/transfer",
        json={
            "from_account": CASH,
            "to_account": DEBT,
            "amount": "500",
            "date": due.isoformat(),
            "status": "pending",
        },
    )
    assert transfer.status_code == 201, transfer.text
    payoff = client.get(root + "/payoff").json()
    assert D(payoff["balance_owed"]) == D(1000)
    next_month = add_months(due, 1)
    next_due = next_month.replace(
        day=min(due.day, monthrange(next_month.year, next_month.month)[1])
    )
    assert payoff["projected_payoff_on"] == next_due.isoformat()
    assert payoff["next_due_on"] != due.isoformat()
    assert payoff["curves"]["scheduled"]["projected_payoff_on"] == next_due.isoformat()


@pytest.mark.parametrize(
    ("as_of", "posted", "paid", "ytd"),
    [
        ("2027-01-16", "2027-01-14", "101.23", "101.23"),
        ("2027-01-16", "2027-01-01", "101.23", "101.23"),
        ("2027-01-16", "2026-12-29", "101.23", "0"),
        ("2027-02-02", "2027-01-30", "101.23", "101.23"),
        ("2027-01-08", "2027-01-14", "0", "0"),
        ("2027-02-01", None, "100.00", "0"),
    ],
)
def test_first_interest_posting_replaces_its_installment(
    admin_client: TestClient, pinned_clock: PinnedClock, as_of, posted, paid, ytd
) -> None:
    pinned_clock.set(datetime.combine(date.fromisoformat(as_of), datetime.min.time(), UTC))
    client = admin_client
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    category = _account(client, "category_expense", INTEREST)
    started = date(2026, 12, 1)
    _value(client, loan, started, "-10000")
    terms = _terms(
        started,
        first_payment_on="2027-01-01",
        required_payment="500",
        interest_category_id=category,
    )
    terms.update(annual_rate="12", original_amount="10000")
    assert client.put(f"/accounts/{loan}/loan-terms", json=terms).is_success
    if posted is not None:
        _category_payment(client, date.fromisoformat(posted), D("101.23"))
    payoff = client.get(f"/accounts/{loan}/payoff").json()
    assert D(payoff["interest_paid_to_date"]) == D(paid)
    assert D(payoff["interest_paid_ytd"]) == D(ytd)
    assert D(payoff["history"][-1]["cumulative_interest"]) == D(paid)


def test_chart_history_shows_estimates_before_the_first_imported_balance(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    pinned_clock.set(datetime(2027, 2, 1, tzinfo=UTC))
    loan = _account(admin_client, "loan", DEBT)
    _value(admin_client, loan, date(2027, 1, 20), "-9600")
    request = _terms(date(2026, 12, 1), first_payment_on="2027-01-01", required_payment="500")
    request.update(annual_rate="12", original_amount="10000")
    assert admin_client.put(f"/accounts/{loan}/loan-terms", json=request).is_success
    payoff = admin_client.get(f"/accounts/{loan}/payoff").json()
    history = {row["date"]: row for row in payoff["history"]}
    assert D(history["2026-12-01"]["cumulative_interest"]) == 0
    assert D(history["2027-01-31"]["cumulative_interest"]) == D("100.00")
    assert D(history["2027-02-01"]["cumulative_interest"]) == D("100.00")


def test_unbooked_payment_keeps_its_accrual_when_today_reaches_the_due_date(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    pinned_clock.set(datetime(2027, 1, 31, tzinfo=UTC))
    loan = _account(admin_client, "loan", DEBT)
    root = f"/accounts/{loan}"
    started = date(2027, 1, 1)
    _value(admin_client, loan, started, "-10000")
    terms = _terms(started, first_payment_on="2027-02-01", required_payment="10050")
    terms.update(annual_rate="12", original_amount="10000")
    assert admin_client.put(root + "/loan-terms", json=terms).is_success
    before = admin_client.get(root + "/payoff").json()
    pinned_clock.set(datetime(2027, 2, 1, tzinfo=UTC))
    on_due = admin_client.get(root + "/payoff").json()
    for payoff in (before, on_due):
        assert D(payoff["interest_paid_to_date"]) == 0
        assert D(payoff["interest_still_to_pay"]) == D("100.50")
        assert payoff["projected_payoff_on"] == "2027-03-01"


def test_recorded_interest_only_payment_settles_accrual_on_its_due_date(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    pinned_clock.set(datetime(2027, 2, 1, tzinfo=UTC))
    client = admin_client
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    category = _account(client, "category_expense", INTEREST)
    root = f"/accounts/{loan}"
    started = date(2027, 1, 1)
    _value(client, loan, started, "-10000")
    terms = _terms(
        started,
        first_payment_on="2027-02-01",
        required_payment="500",
        interest_only_until="2027-03-01",
        balloon_on="2027-03-01",
        interest_category_id=category,
    )
    terms.update(annual_rate="12", original_amount="10000")
    assert client.put(root + "/loan-terms", json=terms).is_success
    _category_payment(client, date(2027, 2, 1), D("100"))
    for day in (1, 2):
        pinned_clock.set(datetime(2027, 2, day, tzinfo=UTC))
        payoff = client.get(root + "/payoff").json()
        assert payoff["projected_payoff_on"] == "2027-03-01"
        assert D(payoff["interest_paid_to_date"]) == D("100")
        assert D(payoff["interest_still_to_pay"]) == D("100")
        for key in ("required", "scheduled"):
            assert D(payoff["curves"][key]["points"][-1]["cumulative_interest"]) == D("200")


def test_chart_month_keeps_fractional_cents_until_display(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    pinned_clock.set(datetime(2027, 1, 16, tzinfo=UTC))
    client = admin_client
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    category = _account(client, "category_expense", INTEREST)
    started = date(2027, 1, 1)
    _value(client, loan, started, "-1000")
    terms = _terms(
        started,
        first_payment_on="2027-02-01",
        required_payment="100",
        interest_category_id=category,
    )
    terms.update(annual_rate="12", original_amount="1000", term_months=12)
    assert client.put(f"/accounts/{loan}/loan-terms", json=terms).is_success
    _category_payment(client, date(2027, 1, 15), D("10.004"))
    _category_payment(client, date(2027, 2, 10), D("20.004"))
    payoff = client.get(f"/accounts/{loan}/payoff").json()
    points = payoff["curves"]["required"]["points"]
    february = next(point for point in points if point["date"] == "2027-02-28")
    assert D(february["cumulative_interest"]) == D("40.008")


def test_a_late_posting_years_after_origination_keeps_each_earlier_installment(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    pinned_clock.set(datetime(2027, 1, 16, tzinfo=UTC))
    client = admin_client
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    category = _account(client, "category_expense", INTEREST)
    started = date(2023, 12, 1)
    _value(client, loan, started, "-10000")
    terms = _terms(
        started,
        first_payment_on="2024-01-01",
        required_payment="500",
        interest_only_until="2027-12-01",
        interest_category_id=category,
    )
    terms.update(annual_rate="12", original_amount="10000")
    assert client.put(f"/accounts/{loan}/loan-terms", json=terms).is_success
    _category_payment(client, date(2027, 1, 14), D("101.23"))
    payoff = client.get(f"/accounts/{loan}/payoff").json()
    assert D(payoff["interest_paid_to_date"]) == D("3701.23")
    assert D(payoff["history"][-2]["cumulative_interest"]) == D("3600.00")


def test_payoff_includes_a_booked_future_draw_before_the_terms_start(
    admin_client: TestClient, pinned_clock: PinnedClock
) -> None:
    pinned_clock.set(datetime.combine(today().replace(month=4, day=15), datetime.min.time(), UTC))
    loan = _account(admin_client, "loan", DEBT)
    _account(admin_client, "checking", CASH)
    draw = today().replace(month=5, day=5)
    start = draw.replace(day=10)
    first_due = add_months(start, 1).replace(day=10)
    root = f"/accounts/{loan}"
    payload = _terms(start, first_payment_on=first_due.isoformat(), required_payment="1000")
    payload.update(annual_rate="0", original_amount="3000")
    response = admin_client.put(root + "/loan-terms", json=payload)
    assert response.is_success, response.text
    _payment(admin_client, draw, "3000", draw=True)

    response = admin_client.get(root + "/payoff")
    assert response.is_success, response.text
    payoff = response.json()
    assert D(payoff["balance_owed"]) == D(0)
    for key in ("required", "scheduled"):
        curve = payoff["curves"][key]
        points = {point["date"]: D(point["balance_owed"]) for point in curve["points"]}
        assert points[draw.replace(day=31).isoformat()] == D(3000)
        assert points[first_due.replace(day=30).isoformat()] == D(2000)
        assert curve["projected_payoff_on"] == add_months(first_due, 2).replace(day=10).isoformat()


def test_terms_writes_are_scoped_and_rate_notes_are_encrypted(admin_client: TestClient) -> None:
    client = admin_client
    loan = _account(client, "loan", DEBT)
    cash = _account(client, "checking", CASH)
    root = f"/accounts/{loan}/loan-terms"
    started = today()
    request = _terms(started)
    assert client.get(root).json() is None
    assert client.put(f"/accounts/{cash}/loan-terms", json=request).status_code == 422
    assert client.get(f"/accounts/{cash}/payoff").status_code == 422
    invalid_options = client.get(
        f"/accounts/{loan}/payoff", params={"once_on": today().isoformat()}
    )
    assert invalid_options.status_code == 422, invalid_options.text
    assert client.put(root, json=request).is_success
    note = "Synthetic lender notice"
    effective = (started + timedelta(days=40)).isoformat()
    rate = {"effective_on": effective, "annual_rate": "7.125", "note": note}
    assert client.post(root + "/rates", json=rate).is_success
    assert client.get(root).json()["rates"][-1]["note"] == note
    with db.get_sessionmaker()() as session:
        encrypted = session.scalar(
            text("SELECT note_enc FROM loan_rates WHERE note_enc IS NOT NULL")
        )
        assert note.encode() not in encrypted
        actions = session.execute(
            text("SELECT action FROM audit_log WHERE entity_id = :loan"),
            {"loan": loan},
        ).scalars()
        assert {"loan.terms_set", "loan.rate_changed"} <= set(actions)
    for scope in ("read", "write"):
        response = client.post("/tokens", json={"name": scope, "scopes": [scope]})
        token = response.json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        if scope == "read":
            assert client.put(root, json=request, headers=headers).status_code == 403
        else:
            written = client.put(root, json=request, headers=headers)
            assert written.status_code == 204, written.text
            assert not written.content
    assert client.delete(root + "/rates", params={"effective_on": effective}).status_code == 204
    assert len(client.get(root).json()["rates"]) == 1
    assert client.delete(root).status_code == 204
    assert client.get(root).json() is None


def test_feed_and_terms_keep_the_loan_register_authoritative(harness: FeedHarness) -> None:
    client = harness.client
    connection = _connect_loan(harness, "-450000")
    loan = next(a["id"] for a in client.get("/accounts").json() if a["path"] == LOAN)
    root = f"/accounts/{loan}"
    before = _rows(client, LOAN)
    net_worth = client.get("/networth").json()["net_worth"]
    assert client.put(root + "/loan-terms", json=_terms(today() - timedelta(days=40))).is_success
    assert client.post(
        root + "/loan-terms/rates",
        json={
            "effective_on": today().isoformat(),
            "annual_rate": "6.5",
        },
    ).is_success
    assert client.get(root + "/payoff", params={"extra": "5"}).is_success
    assert _rows(client, LOAN) == before
    assert client.get("/networth").json()["net_worth"] == net_worth
    harness.use_payload(_loan_payload("-449000", [_lender_row(0, "1000")]))
    harness.sync(connection)
    assert _balance(client, LOAN) == D("-449000")
    synced = _rows(client, LOAN)
    harness.sync(connection)
    assert _rows(client, LOAN) == synced
    assert D(client.get(root + "/payoff").json()["balance_owed"]) == D("449000")


def test_payoff_is_a_short_read_with_ten_years_of_history(admin_client: TestClient) -> None:
    client = admin_client
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    interest = _account(client, "category_expense", INTEREST)
    started = add_months(today(), -120)
    _value(client, loan, started, "-450000")
    with db.get_sessionmaker()() as session:
        for i in range(1, 121):
            on = add_months(started, i)
            ledger.create_transfer(
                session,
                from_account_ref=CASH,
                to_account_ref=DEBT,
                amount=D(500),
                date=on,
                token=None,
                origin=Origin.IMPORT,
                requested_status=Status.POSTED,
            )
            ledger.create_flat_transaction(
                session,
                account_ref=CASH,
                category_ref=INTEREST,
                amount=D(-2000),
                date=on,
                token=None,
                origin=Origin.IMPORT,
                requested_status=Status.POSTED,
            )
        session.commit()
    root = f"/accounts/{loan}"
    saved = client.put(root + "/loan-terms", json=_terms(started, interest_category_id=interest))
    assert saved.is_success, saved.text
    payoff, duration = _timed_payoff(client, root + "/payoff", {"extra": "250"})
    assert payoff.is_success, payoff.text
    assert D(payoff.json()["balance_owed"]) == D("390000")
    assert len(payoff.json()["history"]) >= 120
    assert duration < 1, f"payoff took {duration:.3f}s"


def _monthly_transfer(
    client: TestClient,
    on: date,
    *,
    amount: str = "500.00",
    count: int | None = None,
) -> str:
    response = client.post(
        "/schedules",
        json={
            "account": CASH,
            "counterparty_account": DEBT,
            "amount": f"-{amount}",
            "rrule": "FREQ=MONTHLY" if count is None else f"FREQ=MONTHLY;COUNT={count}",
            "dtstart": on.isoformat(),
        },
    )
    assert response.is_success, response.text
    return response.json()["id"]


def _payment(client: TestClient, on: date, amount: str, *, draw: bool = False) -> str:
    result = client.post(
        "/transactions/transfer",
        json={
            "from_account": DEBT if draw else CASH,
            "to_account": CASH if draw else DEBT,
            "amount": amount,
            "date": on.isoformat(),
            "status": "pending",
        },
    )
    assert result.status_code == 201, result.text
    return result.json()["id"]


def test_an_entered_installment_keeps_its_slot_after_moving_into_today(
    admin_client: TestClient,
    pinned_clock: PinnedClock,
) -> None:
    client = admin_client
    pinned_clock.set(datetime(2026, 12, 12, 12, tzinfo=UTC))
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    started, due = date(2026, 12, 1), date(2027, 1, 1)
    _value(client, loan, started, "-1500")
    root = f"/accounts/{loan}"
    request = _terms(started, first_payment_on=due.isoformat(), required_payment="500")
    request["annual_rate"] = "0"
    assert client.put(root + "/loan-terms", json=request).is_success
    schedule = _monthly_transfer(client, due)
    first = min(
        client.get(f"/schedules/{schedule}").json()["instances"], key=lambda row: row["date"]
    )
    occurrence = first["transaction_id"]
    resc = client.post(f"/expected/{occurrence}/reschedule", json={"date": "2026-12-28"})
    assert resc.is_success, resc.text
    entered = client.post(f"/expected/{occurrence}/enter")
    assert entered.is_success, entered.text
    before = client.get(root + "/payoff").json()
    pinned_clock.set(datetime(2026, 12, 28, 12, tzinfo=UTC))
    after = client.get(root + "/payoff").json()
    assert D(before["balance_owed"]) == D(1500)
    assert D(after["balance_owed"]) == D(1000)
    for payoff in (before, after):
        assert payoff["curves"]["required"]["projected_payoff_on"] == "2027-03-01"
        assert payoff["curves"]["scheduled"]["projected_payoff_on"] == "2027-03-01"


def test_daily_accrual_survives_an_off_cycle_register_payment(
    admin_client: TestClient,
    pinned_clock: PinnedClock,
) -> None:
    client = admin_client
    pinned_clock.set(datetime(2026, 12, 22, 12, tzinfo=UTC))
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    started = date(2026, 12, 1)
    due = date(2027, 1, 1)
    _value(client, loan, started, "-1000")
    root = f"/accounts/{loan}"
    request = _terms(
        started,
        first_payment_on=due.isoformat(),
        required_payment="500",
        interest_method="daily_simple",
    )
    request.update(original_amount="1000", annual_rate="3.65")
    assert client.put(root + "/loan-terms", json=request).is_success
    _payment(client, date(2026, 12, 11), "100")
    payoff = client.get(root + "/payoff").json()
    assert D(payoff["interest_still_to_pay"]) == D("4.14")


def test_rate_reset_uses_the_same_dated_draw_before_and_after_today(
    admin_client: TestClient,
    pinned_clock: PinnedClock,
) -> None:
    client = admin_client
    pinned_clock.set(datetime(2026, 12, 28, 12, tzinfo=UTC))
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    started = date(2026, 12, 1)
    due = date(2027, 2, 1)
    _value(client, loan, started, "-1000")
    root = f"/accounts/{loan}"
    request = _terms(started, first_payment_on=due.isoformat())
    request.update(original_amount="1000", annual_rate="0", term_months=2)
    assert client.put(root + "/loan-terms", json=request).is_success
    reset = date(2027, 1, 15)
    assert client.post(
        root + "/loan-terms/rates",
        json={
            "effective_on": reset.isoformat(),
            "annual_rate": "12",
        },
    ).is_success
    _payment(client, reset, "1000", draw=True)
    before = client.get(root + "/payoff").json()
    pinned_clock.set(datetime.combine(reset, datetime.min.time(), UTC))
    after = client.get(root + "/payoff").json()
    assert D(before["required_payment"]) == D("1015.02")
    assert D(after["required_payment"]) == D("1015.02")


def test_withholding_amount_keeps_only_the_balloon_date(admin_client: TestClient) -> None:
    client = admin_client
    loan = _account(client, "loan", DEBT)
    started = today() - timedelta(days=1)
    balloon_on = (today() + timedelta(days=10)).isoformat()
    _value(client, loan, started, "-500")
    root = f"/accounts/{loan}"
    request = _terms(started, balloon_on=balloon_on)
    request.update(original_amount="500", annual_rate="0")
    assert client.put(root + "/loan-terms", json=request).is_success
    reader = client.post("/tokens", json={"name": "balloon reader", "scopes": ["read"]}).json()[
        "token"
    ]
    result = client.get(
        root + "/payoff",
        params={"withhold": "amount", "extra": "10"},
        headers={"Authorization": f"Bearer {reader}"},
    )
    assert result.is_success, result.text
    for curve in result.json()["curves"].values():
        assert curve["balloon"] == {"date": balloon_on}


def test_due_day_extra_principal_preserves_the_installment(
    admin_client: TestClient,
    pinned_clock: PinnedClock,
) -> None:
    client = admin_client
    pinned_clock.set(datetime(2026, 12, 22, 12, tzinfo=UTC))
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    started, due = date(2026, 12, 1), date(2027, 1, 1)
    _value(client, loan, started, "-1000")
    root = f"/accounts/{loan}"
    request = _terms(
        started,
        first_payment_on=due.isoformat(),
        required_payment="500",
        interest_method="daily_simple",
    )
    request.update(original_amount="1000", annual_rate="3.65")
    assert client.put(root + "/loan-terms", json=request).is_success
    _monthly_transfer(client, due)
    _payment(client, due, "100")
    payoff = client.get(root + "/payoff").json()
    for name in ("required", "scheduled"):
        curve = payoff["curves"][name]
        assert curve["projected_payoff_on"] == "2027-02-01"
        assert D(curve["interest_still_to_pay"]) == D("4.35")


def test_entering_the_only_scheduled_payment_preserves_the_finite_schedule(
    admin_client: TestClient,
    pinned_clock: PinnedClock,
) -> None:
    client = admin_client
    pinned_clock.set(datetime(2026, 12, 12, 12, tzinfo=UTC))
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    started, due = date(2026, 12, 1), date(2027, 1, 1)
    _value(client, loan, started, "-1500")
    root = f"/accounts/{loan}"
    request = _terms(started, first_payment_on=due.isoformat(), required_payment="500")
    request.update(original_amount="1500", annual_rate="0")
    assert client.put(root + "/loan-terms", json=request).is_success
    schedule = _monthly_transfer(client, due, count=1)
    (instance,) = client.get(f"/schedules/{schedule}").json()["instances"]
    before = client.get(root + "/payoff").json()
    entered = client.post(f"/expected/{instance['transaction_id']}/enter")
    assert entered.is_success, entered.text
    after = client.get(root + "/payoff").json()
    for payoff in (before, after):
        assert payoff["has_payment_schedule"]
        assert payoff["projected_payoff_on"] is None
        assert D(payoff["curves"]["scheduled"]["points"][-1]["balance_owed"]) == D(1000)


def test_a_rate_reset_amortizes_only_the_unfilled_dues(
    admin_client: TestClient,
    pinned_clock: PinnedClock,
) -> None:
    client = admin_client
    pinned_clock.set(datetime(2026, 12, 28, 12, tzinfo=UTC))
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    started, due = date(2026, 12, 1), date(2027, 1, 1)
    _value(client, loan, started, "-3000")
    root = f"/accounts/{loan}"
    request = _terms(started, first_payment_on=due.isoformat())
    request.update(original_amount="3000", annual_rate="0", term_months=3)
    assert client.put(root + "/loan-terms", json=request).is_success
    assert client.post(
        root + "/loan-terms/rates",
        json={
            "effective_on": due.isoformat(),
            "annual_rate": "12",
        },
    ).is_success
    _payment(client, due, "1000")
    before = client.get(root + "/payoff").json()
    pinned_clock.set(datetime(2027, 1, 1, 12, tzinfo=UTC))
    after = client.get(root + "/payoff").json()
    for payoff in (before, after):
        assert payoff["next_due_on"] == "2027-02-01"
        assert D(payoff["required_payment"]) == D("1015.02")


def test_scheduled_recast_clears_rounding_at_maturity(
    admin_client: TestClient,
    pinned_clock: PinnedClock,
) -> None:
    client = admin_client
    pinned_clock.set(datetime(2026, 12, 1, 12, tzinfo=UTC))
    loan = _account(client, "loan", DEBT)
    _account(client, "checking", CASH)
    started, due = date(2026, 12, 1), date(2027, 1, 1)
    _value(client, loan, started, "-10000")
    root = f"/accounts/{loan}"
    request = _terms(started, first_payment_on=due.isoformat(), interest_method="daily_simple")
    request.update(original_amount="10000", annual_rate="36.5", term_months=2)
    assert client.put(root + "/loan-terms", json=request).is_success
    _monthly_transfer(client, due, count=2, amount="5233.68")
    payoff = client.get(
        root + "/payoff",
        params={
            "once_amount": "5000",
            "once_on": "2026-12-21",
            "recast": "true",
        },
    ).json()
    recast = payoff["curves"]["what_if"]
    assert recast["projected_payoff_on"] == "2027-02-01"
    assert D(recast["interest_still_to_pay"]) == D("335.21")
