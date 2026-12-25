"""The MCP Events catalog (#721): every event type's REAL payload, emitted by
the code path that emits it in production, validates against the payload
schema the catalog declares — whole, and with every withholdable field left
out. Adding an event type to the catalog means adding its case here
(``test_every_catalog_type_has_a_case`` fails otherwise)."""

import re
import uuid
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

import purser.db
from purser import event_catalog, privacy
from purser.models import Event
from tests.conftest import today

CASES: dict[str, Callable[..., Any]] = {}


def case(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        CASES[name] = fn
        return fn

    return register


def validate_all(name: str, *, expect: int = 1) -> list[dict[str, Any]]:
    """Project every stored event of ``name`` and validate it (and its
    withheld form) against the declared schema; return the payloads."""
    event_type = event_catalog.get(name)
    assert event_type is not None
    schema = event_type.payload_schema()
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
    )
    out = []
    with purser.db.get_sessionmaker()() as session:
        events = session.execute(select(Event).where(Event.type == name)).scalars().all()
        assert len(events) >= expect, f"no {name} event was emitted"
        for event in events:
            data = event_type.project(session, event)
            validator.validate(data)
            for field in privacy.WITHHOLDABLE:
                validator.validate(event_catalog.disclose(event_type, data, {field}))
            withheld = event_catalog.disclose(event_type, data, set(privacy.WITHHOLDABLE))
            validator.validate(withheld)
            for key in event_type.amounts:
                assert key not in withheld
            # What withholding amounts leaves of a real payload: no decimal
            # but those the type keeps on purpose (#627 release review M1).
            left = {k for k, v in withheld.items() if isinstance(v, str) and DECIMAL.match(v)}
            assert left <= set(event_type.kept), (name, left - set(event_type.kept))
            # Triage only: never a payee name or a description.
            assert not set(data) & {"payee", "description", "memo", "name", "label", "message"}
            out.append(data)
    return out


def test_every_catalog_type_has_a_case() -> None:
    assert set(CASES) == set(event_catalog.BY_NAME)


DECIMAL = re.compile(event_catalog.DECIMAL_PATTERN)


def test_every_decimal_key_is_an_amount_or_kept_on_purpose() -> None:
    """Every payload key the catalog types as a decimal is either a single
    amount (withheld with ``amount``) or kept on purpose (an aggregate, or
    not money): a new type's amount cannot go out undeclared, as the split
    backing events' ``line_amount`` did on ``GET /events`` (#627 release
    review M1). Derived from the schemas, never from a list here."""
    unclassified = {}
    for event_type in event_catalog.CATALOG:
        decimal = {
            key
            for key, schema in event_type.properties.items()
            if schema.get("pattern") == event_catalog.DECIMAL_PATTERN
        }
        amounts, kept = set(event_type.amounts), set(event_type.kept)
        assert not amounts & kept, event_type.name
        assert amounts | kept <= decimal, (event_type.name, (amounts | kept) - decimal)
        if decimal - amounts - kept:
            unclassified[event_type.name] = sorted(decimal - amounts - kept)
    assert not unclassified, unclassified


def test_descriptors_are_valid_schemas() -> None:
    for event_type in event_catalog.CATALOG:
        descriptor = event_type.descriptor()
        jsonschema.Draft202012Validator.check_schema(descriptor["inputSchema"])
        jsonschema.Draft202012Validator.check_schema(descriptor["payloadSchema"])
        assert descriptor["delivery"] == ["poll", "webhook"]
        assert "withhold" in descriptor["inputSchema"]["properties"]


@pytest.fixture
def ledger(admin_client: TestClient) -> TestClient:
    for name, kind, path in [
        ("Checking", "checking", "assets.checking"),
        ("Savings", "savings", "assets.savings"),
    ]:
        assert admin_client.post(
            "/accounts", json={"name": name, "type": kind, "path": path}
        ).is_success
    for name, path in [("Utilities", "expenses.utilities"), ("Dining", "expenses.dining")]:
        admin_client.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )
    return admin_client


def _tx(client: TestClient, amount: str, on: date, status: str, **extra: Any) -> str:
    resp = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.utilities",
            "amount": amount,
            "date": on.isoformat(),
            "payee": "City Utilities",
            "status": status,
            **extra,
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


@case("transaction.posted")
def test_transaction_posted(ledger: TestClient) -> None:
    tx = _tx(ledger, "-40.00", today(), "posted")
    (data,) = validate_all("transaction.posted")
    assert data["transaction_id"] == tx and data["account"] == "assets.checking"
    assert data["category"] == "expenses.utilities" and data["amount"] == "-40.0000"


@case("transaction.voided")
def test_transaction_voided(ledger: TestClient) -> None:
    tx = _tx(ledger, "-40.00", today(), "posted")
    resp = ledger.post(f"/transactions/{tx}/void", json={"note": "synthetic duplicate"})
    assert resp.status_code == 200, resp.text
    pending = _tx(ledger, "-15.00", today(), "pending")
    assert ledger.post(f"/transactions/{pending}/void").status_code == 200
    by_status = {d["prior_status"]: d for d in validate_all("transaction.voided", expect=2)}
    posted, voided_pending = by_status["posted"], by_status["pending"]
    assert posted["transaction_id"] == tx and posted["voided_id"] != resp.json()["voided_id"] == tx
    assert "reason" not in posted and "duplicate_of" not in posted
    assert posted["account"] == "assets.checking" and posted["amount"] == "-40.0000"
    assert voided_pending["voided_id"] is None


@case("transaction.restored")
def test_transaction_restored(ledger: TestClient) -> None:
    tx = _tx(ledger, "-40.00", today(), "posted")
    voided = ledger.post(f"/transactions/{tx}/void")
    assert voided.status_code == 200, voided.text
    restored = ledger.post(f"/transactions/{tx}/restore")
    assert restored.status_code == 200, restored.text
    (data,) = validate_all("transaction.restored")
    assert data["transaction_id"] != restored.json()["restored_id"] == tx
    assert data["original_id"] == tx and data["amount"] == "-40.0000"


@case("bill.late")
def test_bill_late(ledger: TestClient) -> None:
    # Entered by hand after the fact: late once past the matcher's 5-day date
    # window plus 2 days (#824).
    tx = _tx(ledger, "-60.00", today() - timedelta(days=8), "expected")
    ledger.post("/webhooks/deliver")
    (data,) = validate_all("bill.late")
    assert data["transaction_id"] == tx and data["aging_days"] == 8
    assert data["amount"] == "-60.0000" and data["account"] == "assets.checking"


@case("forecast.shortfall")
def test_forecast_shortfall(ledger: TestClient) -> None:
    from purser import schedules

    checking = next(a for a in ledger.get("/accounts").json() if a["path"] == "assets.checking")
    resp = ledger.patch(f"/accounts/{checking['id']}", json={"min_balance": "100.00"})
    assert resp.status_code == 200, resp.text
    _tx(ledger, "300.00", today() - timedelta(days=20), "posted", category="expenses.dining")
    _tx(ledger, "-250.00", today() + timedelta(days=5), "expected")
    schedules.shortfall_scan_job()
    (data,) = validate_all("forecast.shortfall")
    assert data["account"] == "assets.checking" and data["min_balance"] == "100.0000"


@case("budget.threshold")
def test_budget_threshold(ledger: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from purser import budgets
    from purser.core import budgets as core

    monkeypatch.setattr(budgets, "LATE_POSTING_DAYS", 0)
    start = core.add_months(core.month_start(today()), -1)
    _tx(ledger, "-150.00", today(), "posted", category="expenses.dining")
    resp = ledger.post(
        "/budgets",
        json={
            "name": "Household",
            "starts_on": start.isoformat(),
            "lines": [
                {
                    "category": "expenses.dining",
                    "amount": "100.00",
                    "effective_from": start.isoformat(),
                }
            ],
            "activate": True,
        },
    )
    assert resp.status_code == 201, resp.text
    budgets.threshold_check_job()
    datas = validate_all("budget.threshold")
    assert {d["level"] for d in datas} <= {"over", "projected_over"}
    assert datas[0]["category"] == "expenses.dining"


@case("suggestion.created")
def test_suggestion_created(ledger: TestClient, migrated_engine: Engine) -> None:
    from tests.test_event_subscriptions import _suggest

    _suggest(migrated_engine)
    datas = validate_all("suggestion.created")
    pair = next(d for d in datas if d["kind"] == "transfer_pair")
    assert pair["account"] == "assets.checking" and pair["amount"] is not None


def _estimated_bill(client: TestClient) -> tuple[dict[str, Any], dict[str, Any], date]:
    schedule = client.post(
        "/schedules",
        json={
            "name": "Water Bill",
            "account": "assets.checking",
            "category": "expenses.utilities",
            "rrule": "FREQ=MONTHLY",
            "amount_type": "estimated",
            "estimate_basis": "last",
            "amount": "-100.00",
            "autopost_policy": "wait_for_match",
            "payee": "City Water",
        },
    ).json()
    instance = client.get(f"/schedules/{schedule['id']}").json()["instances"][0]
    return schedule, instance, date.fromisoformat(instance["date"])


def _match_at(client: TestClient, engine: Engine, amount: str) -> dict[str, Any]:
    from tests.test_matching import _imported

    schedule, instance, due = _estimated_bill(client)
    posted = _imported(client, engine, "assets.checking", amount, due, "CITY WATER")
    resp = client.post(
        "/matching/match", json={"expected_id": instance["transaction_id"], "posted_id": posted}
    )
    assert resp.status_code == 200, resp.text
    return schedule


@case("recurring.price_changed")
def test_recurring_price_changed(ledger: TestClient, migrated_engine: Engine) -> None:
    schedule = _match_at(ledger, migrated_engine, "-80.00")
    (data,) = validate_all("recurring.price_changed")
    assert data["schedule_id"] == schedule["id"]
    assert data["account"] == "assets.checking" and data["category"] == "expenses.utilities"


def test_recurring_price_changed_on_a_fixed_amount(
    ledger: TestClient, migrated_engine: Engine
) -> None:
    """A fixed schedule's amount updated to a new price (decision 197)."""
    from tests import test_amount_option as option

    ledger.post(
        "/categories",
        json={"name": "Streaming", "type": "category_expense", "path": "expenses.streaming"},
    )
    schedule = option._schedule(ledger)
    resp = ledger.patch(f"/schedules/{schedule['id']}", json={"amount": option.NEW})
    assert resp.status_code == 200, resp.text
    (fixed,) = [d for d in validate_all("recurring.price_changed") if d["fixed"]]
    assert fixed["schedule_id"] == schedule["id"] and "suggestion_id" not in fixed
    assert fixed["match_id"] is None and fixed["category"] == "expenses.streaming"


@case("variance.threshold")
def test_variance_threshold(ledger: TestClient, migrated_engine: Engine) -> None:
    _match_at(ledger, migrated_engine, "-140.00")
    (data,) = validate_all("variance.threshold")
    assert data["account"] == "assets.checking" and data["expected_amount"] is not None


@case("asset.stale")
def test_asset_stale(admin_client: TestClient) -> None:
    from purser import assets

    resp = admin_client.post(
        "/accounts",
        json={
            "name": "House",
            "type": "property",
            "path": f"assets.house_{uuid.uuid4().hex[:6]}",
            "revalue_after_days": 35,
        },
    )
    assert resp.status_code == 201, resp.text
    house = resp.json()
    resp = admin_client.post(
        f"/accounts/{house['id']}/value-changes",
        json={"as_of": (today() - timedelta(days=50)).isoformat(), "amount": "1000.00"},
    )
    assert resp.status_code == 201, resp.text
    assets.stale_check_job()
    (data,) = validate_all("asset.stale")
    assert data["account"] == house["path"] and data["revalue_after_days"] == 35


# -- feed events, through the feed harness (SimpleFIN demo-shaped payloads) --

from tests import test_feed  # noqa: E402
from tests.test_feed import FeedHarness  # noqa: E402
from tests.test_feed_health import AUTH, _connected, _payload, _sync  # noqa: E402

feed_env = test_feed.feed_env
harness = test_feed.harness


@case("feed.auth_required")
def test_feed_auth_required(harness: FeedHarness) -> None:
    _connected(harness, _payload(errlist=AUTH))
    (data,) = validate_all("feed.auth_required")
    assert data["code"] == "con.auth" and data["institution"]


@case("feed.stale")
def test_feed_stale(harness: FeedHarness) -> None:
    connection_id = _connected(harness, _payload(balance_days_ago=10))
    _sync(harness, connection_id, _payload(balance_days_ago=10))
    (data,) = validate_all("feed.stale")
    assert data["account"] == "assets.checking" and data["stale_days"] == 10


@case("balance.drift")
def test_balance_drift(harness: FeedHarness) -> None:
    from tests.test_feed import _recent_epoch, payload_of

    posted = {"id": "t1", "posted": _recent_epoch(5), "amount": "-25.00", "description": "G"}
    harness.use_payload(payload_of([posted], balance="1000.00"))
    connection_id = harness.connect()
    harness.map_new(connection_id, "Demo Checking", "assets.checking")
    harness.sync(connection_id)
    harness.sync(connection_id)
    (data,) = validate_all("balance.drift")
    assert data["account"] == "assets.checking" and data["delta"] == "1025.0000"


@case("feed.sign_changed")
def test_feed_sign_changed(harness: FeedHarness) -> None:
    from tests.test_feed import _recent_epoch, payload_of

    original = {"id": "t1", "posted": _recent_epoch(3), "amount": "-42.00", "description": "C"}
    harness.use_payload(payload_of([original]))
    connection_id = harness.connect()
    harness.map_new(connection_id, "Demo Checking", "assets.checking")
    harness.sync(connection_id)
    harness.use_payload(payload_of([{**original, "id": "t2", "amount": "42.00"}]))
    harness.sync(connection_id)
    (data,) = validate_all("feed.sign_changed")
    assert data["account"] == "assets.checking"
    assert (data["count"], data["skipped"], data["imported"]) == (1, 1, 0)
    assert data["suggestion_id"]


@case("agent_request.queued")
def test_agent_request_queued(admin_client: TestClient) -> None:
    from tests.test_agent_requests import create_request

    created = create_request(admin_client)
    assert validate_all("agent_request.queued") == [
        {
            "request_id": created["id"],
            "mode": "question",
            "kinds": ["page"],
            "follow_up": False,
        }
    ]


@case("agent_request.answered")
def test_agent_request_answered(admin_client: TestClient) -> None:
    from tests.test_agent_requests import claim, create_request, token

    headers, _ = token(admin_client, "read")
    request_id = create_request(admin_client)["id"]
    held = claim(admin_client, request_id, headers)
    response = admin_client.post(
        f"/agent-requests/{request_id}/answer",
        headers=headers,
        json={
            "claim_id": held["claim_id"],
            "text": "The balance looks as expected.",
        },
    )
    assert response.status_code == 200, response.text
    assert validate_all("agent_request.answered") == [
        {
            "request_id": request_id,
            "mode": "question",
            "outcome": "answered",
            "reported_changes": 0,
        }
    ]


@case("loan.terms_set")
@case("loan.rate_changed")
def test_loan_events(admin_client: TestClient) -> None:
    loan = admin_client.post(
        "/accounts",
        json={
            "name": "Example loan",
            "type": "loan",
            "path": "liabilities.example_loan",
        },
    )
    assert loan.is_success, loan.text
    account_id = loan.json()["id"]
    root = f"/accounts/{account_id}/loan-terms"
    opened = admin_client.put(
        root,
        json={
            "original_amount": "100000",
            "annual_rate": "6.125",
            "started_on": today().isoformat(),
            "term_months": 120,
        },
    )
    assert opened.is_success, opened.text
    effective = (today() + timedelta(days=40)).isoformat()
    changed = admin_client.post(
        root + "/rates",
        json={
            "effective_on": effective,
            "annual_rate": "6.25",
            "note": "Example notice",
        },
    )
    assert changed.is_success, changed.text
    assert validate_all("loan.terms_set") == [
        {
            "account": "liabilities.example_loan",
            "account_id": account_id,
            "operation": "set",
        }
    ]
    assert validate_all("loan.rate_changed") == [
        {
            "account": "liabilities.example_loan",
            "account_id": account_id,
            "operation": "set",
            "effective_on": effective,
        }
    ]
