"""The MCP Events catalog (#721): every event type's REAL payload, emitted by
the code path that emits it in production, validates against the payload
schema the catalog declares — whole, and with every withholdable field left
out. Adding an event type to the catalog means adding its case here
(``test_every_catalog_type_has_a_case`` fails otherwise)."""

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
            # Triage only: never a payee name or a description.
            assert not set(data) & {"payee", "description", "memo", "name", "label", "message"}
            out.append(data)
    return out


def test_every_catalog_type_has_a_case() -> None:
    assert set(CASES) == set(event_catalog.BY_NAME)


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


@case("bill.late")
def test_bill_late(ledger: TestClient) -> None:
    tx = _tx(ledger, "-60.00", today() - timedelta(days=4), "expected")
    ledger.post("/webhooks/deliver")
    (data,) = validate_all("bill.late")
    assert data["transaction_id"] == tx and data["aging_days"] == 4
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
    """#715's variant: a fixed amount's new price, with its card."""
    from tests import test_price_changes as pc

    ledger.post(
        "/categories",
        json={"name": "Streaming", "type": "category_expense", "path": "expenses.streaming"},
    )
    schedule = pc._charges(ledger, migrated_engine, [pc.OLD, pc.NEW, pc.NEW])
    pc._run(ledger)
    datas = validate_all("recurring.price_changed")
    fixed = next(d for d in datas if d["fixed"])
    assert fixed["schedule_id"] == schedule["id"] and fixed["suggestion_id"]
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
