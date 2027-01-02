"""The daily budget check and its event (issue #706, decision 145):
``budget.threshold`` once per line, period and level for the active budget's
expense lines, the ``whats_new`` budget section, and the payload a webhook
delivers. Synthetic data only, dates from the pinned clock."""

import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import budgets, digest, events, webhooks
from purser.core import budgets as core
from purser.models import Account, Event
from tests.conftest import today

EVENT = budgets.THRESHOLD_EVENT

CATEGORIES = [
    ("Expenses", "category_expense", "expenses"),
    ("Dining", "category_expense", "expenses.dining"),
    ("Coffee", "category_expense", "expenses.dining.coffee"),
    ("Groceries", "category_expense", "expenses.groceries"),
    ("Travel", "category_expense", "expenses.travel"),
    ("Utilities", "category_expense", "expenses.utilities"),
    ("Income", "category_income", "income"),
    ("Salary", "category_income", "income.salary"),
]


def _post(client: TestClient, category: str, amount: str, on: date) -> None:
    resp = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": category,
            "amount": amount,
            "date": on.isoformat(),
            "status": "posted",
        },
    )
    assert resp.status_code == 201, resp.text


@pytest.fixture(autouse=True)
def current_period_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests judge the current period alone, whatever day of the month
    the suite runs on; the late-posting test widens it again."""
    monkeypatch.setattr(budgets, "LATE_POSTING_DAYS", 0)


@pytest.fixture
def world(admin_client: TestClient) -> TestClient:
    """Checking, a category tree, spending this month and last month."""
    assert admin_client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    ).is_success
    for name, type_, path in CATEGORIES:
        resp = admin_client.post("/categories", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    first = core.month_start(today())
    last_month = core.add_months(first, -1)
    _post(admin_client, "expenses.dining", "-200.00", last_month)
    _post(admin_client, "expenses.dining", "-120.00", first)
    _post(admin_client, "expenses.dining.coffee", "-30.00", today())
    _post(admin_client, "expenses.dining", "15.00", today())  # a refund
    _post(admin_client, "expenses.groceries", "-90.00", first)
    _post(admin_client, "expenses.travel", "-400.00", today())
    _post(admin_client, "income.salary", "2500.00", first)
    return admin_client


def _create(client: TestClient, name: str, lines: list[dict[str, Any]], **body: Any) -> str:
    start = core.add_months(core.month_start(today()), -1)
    resp = client.post(
        "/budgets",
        json={"name": name, "starts_on": start.isoformat(), "lines": lines, **body},
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _monthly(category: str, amount: str) -> dict[str, Any]:
    start = core.add_months(core.month_start(today()), -1)
    return {"category": category, "amount": amount, "effective_from": start.isoformat()}


def _events(session: Session) -> list[Event]:
    session.expire_all()
    return list(
        session.execute(select(Event).where(Event.type == EVENT).order_by(Event.at, Event.id))
        .scalars()
        .all()
    )


def _fired(session: Session) -> set[tuple[str, str, str]]:
    return {
        (e.payload["category"], e.payload["period"], e.payload["level"]) for e in _events(session)
    }


def _month() -> str:
    return f"{today().year:04d}-{today().month:02d}"


def _year() -> str:
    return f"{today().year:04d}"


class TestThresholdCheck:
    def test_fires_once_per_line_period_and_level(
        self, world: TestClient, db_session: Session
    ) -> None:
        _create(
            world,
            "Household",
            [
                _monthly("expenses.dining", "100.00"),  # 135.00 spent: over
                _monthly("expenses.dining.coffee", "20.00"),  # a sub-allocation, 30.00: over
                _monthly("expenses.groceries", "500.00"),  # 90.00: on track
                {"category": "expenses.travel", "period": "yearly", "amount": "300.00"},
                _monthly("income.salary", "1000.00"),  # 2500.00 received: not an alert
            ],
            activate=True,
        )
        assert budgets.emit_thresholds(db_session) == 3
        db_session.commit()
        assert _fired(db_session) == {
            ("expenses.dining", _month(), "over"),
            ("expenses.dining.coffee", _month(), "over"),
            ("expenses.travel", _year(), "over"),
        }
        # A re-run, and the scheduled job itself, are silent.
        assert budgets.emit_thresholds(db_session) == 0
        db_session.commit()  # emit_once holds its advisory locks to commit
        budgets.threshold_check_job()
        assert len(_events(db_session)) == 3

    def test_projected_over_then_over_fire_once_each(
        self, world: TestClient, db_session: Session
    ) -> None:
        resp = world.post(
            "/schedules",
            json={
                "name": "Power",
                "account": "assets.checking",
                "rrule": "FREQ=DAILY",
                # Due from today and waiting for the bank, so a bill is still to
                # come this month on its last day too.
                "dtstart": today().isoformat(),
                "autopost_policy": "wait_for_match",
                "amount_type": "fixed",
                "amount": "-5.00",
                "category": "expenses.utilities",
            },
        )
        assert resp.status_code == 201, resp.text
        _create(world, "Household", [_monthly("expenses.utilities", "4.00")], activate=True)
        assert budgets.emit_thresholds(db_session) == 1
        db_session.commit()
        (projected,) = _events(db_session)
        assert projected.payload["level"] == "projected_over"
        assert Decimal(projected.payload["scheduled_remaining"]) >= Decimal("5.00")
        assert projected.payload["actual"] == "0.00"

        _post(world, "expenses.utilities", "-6.00", today())
        assert budgets.emit_thresholds(db_session) == 1
        assert budgets.emit_thresholds(db_session) == 0
        db_session.commit()
        assert [e.payload["level"] for e in _events(db_session)] == ["projected_over", "over"]

    def test_over_is_not_followed_by_projected_over(
        self, world: TestClient, db_session: Session
    ) -> None:
        assert world.post(
            "/schedules",
            json={
                "name": "Power",
                "account": "assets.checking",
                "rrule": "FREQ=DAILY",
                "amount_type": "fixed",
                "amount": "-5.00",
                "category": "expenses.utilities",
            },
        ).is_success
        _post(world, "expenses.utilities", "-6.00", today())
        _create(world, "Household", [_monthly("expenses.utilities", "4.00")], activate=True)
        assert budgets.emit_thresholds(db_session) == 1
        db_session.commit()
        # A refund brings the actual back under; the bills still to come
        # would take it over, but the month was already reported over.
        _post(world, "expenses.utilities", "6.00", today())
        assert budgets.emit_thresholds(db_session) == 0
        assert [e.payload["level"] for e in _events(db_session)] == ["over"]

    def test_no_active_budget_does_nothing_and_inactive_budgets_are_ignored(
        self, world: TestClient, db_session: Session
    ) -> None:
        _create(world, "Scenario", [_monthly("expenses.dining", "1.00")])
        assert budgets.emit_thresholds(db_session) == 0
        active = _create(world, "Household", [_monthly("expenses.groceries", "10.00")])
        assert world.patch(f"/budgets/{active}", json={"active": True}).status_code == 200
        assert budgets.emit_thresholds(db_session) == 1
        db_session.commit()
        (event,) = _events(db_session)
        assert event.payload["category"] == "expenses.groceries"
        assert event.payload["budget_id"] == active

    def test_a_status_read_never_emits(self, world: TestClient, db_session: Session) -> None:
        budget = _create(world, "Household", [_monthly("expenses.dining", "1.00")], activate=True)
        for ref in (budget, "active"):
            body = world.get(f"/budgets/{ref}/status").json()
            assert body["counts"]["over"] == 1
        assert world.get(f"/budgets/{budget}/status", params={"period": _year()}).is_success
        assert _events(db_session) == []

    def test_switching_the_active_budget_does_not_replay(
        self, world: TestClient, db_session: Session
    ) -> None:
        _create(world, "Household", [_monthly("expenses.dining", "100.00")], activate=True)
        assert budgets.emit_thresholds(db_session) == 1
        db_session.commit()
        other = _create(
            world,
            "Lean",
            [_monthly("expenses.dining", "50.00"), _monthly("expenses.groceries", "10.00")],
        )
        assert world.patch(f"/budgets/{other}", json={"active": True}).status_code == 200
        # Dining was already reported over this month; groceries is new.
        assert budgets.emit_thresholds(db_session) == 1
        db_session.commit()
        latest = _events(db_session)[-1]
        assert (latest.payload["category"], latest.payload["budget_id"]) == (
            "expenses.groceries",
            other,
        )

    def test_the_previous_month_is_checked_while_late_rows_post(
        self, world: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _create(world, "Household", [_monthly("expenses.dining", "150.00")], activate=True)
        # This month: 135.00 of 150.00, on track. Last month: 200.00, over.
        assert budgets.emit_thresholds(db_session) == 0
        monkeypatch.setattr(budgets, "LATE_POSTING_DAYS", 31)
        assert budgets.emit_thresholds(db_session) == 1
        db_session.commit()
        (event,) = _events(db_session)
        last = core.add_months(core.month_start(today()), -1)
        assert event.payload["period"] == f"{last.year:04d}-{last.month:02d}"
        assert event.payload["level"] == "over"
        assert event.payload["scheduled_remaining"] == "0.00"  # a closed period

    def test_the_key_names_the_category_period_and_level(
        self, world: TestClient, db_session: Session
    ) -> None:
        _create(world, "Household", [_monthly("expenses.dining", "100.00")], activate=True)
        budgets.emit_thresholds(db_session)
        db_session.commit()
        (event,) = _events(db_session)
        dining_id = db_session.execute(
            select(Account.id).where(Account.path == "expenses.dining")
        ).scalar_one()
        assert event.dedup_key == f"{dining_id}:{_month()}:over"
        assert event.dedup_key == budgets.threshold_key(dining_id, _month(), "over")


class TestPayload:
    def test_event_and_webhook_payload_shape(self, world: TestClient, db_session: Session) -> None:
        budget = _create(world, "Household", [_monthly("expenses.dining", "100.00")], activate=True)
        budgets.emit_thresholds(db_session)
        db_session.commit()
        (listed,) = world.get("/events", params={"type": EVENT}).json()
        assert listed["entity_type"] == "budget"
        assert listed["entity_id"] == budget
        assert listed["payload"] == {
            "budget_id": budget,
            "category": "expenses.dining",
            "period": _month(),
            "level": "over",
            "budget": "100.00",
            "actual": "135.00",
            "scheduled_remaining": "0.00",
        }
        # No budget name (plain user text) rides on the event.
        assert "Household" not in json.dumps(listed["payload"])
        (event,) = _events(db_session)
        body = json.loads(webhooks._event_body(event, session=db_session))
        assert body["type"] == EVENT and body["payload"] == listed["payload"]


class TestWhatsNew:
    def _emit(self, session: Session, category: str, level: str, **amounts: str) -> None:
        events.emit(
            session,
            type_=EVENT,
            entity_type="budget",
            entity_id=uuid.uuid4(),
            payload={
                "budget_id": "b",
                "category": category,
                "period": "2026-11",
                "level": level,
                "budget": amounts.get("budget", "100.00"),
                "actual": amounts.get("actual", "0.00"),
                "scheduled_remaining": amounts.get("scheduled", "0.00"),
            },
            dedup_key=f"{category}:{level}",
        )

    def test_quiet_budget_section(self, clean_db: None, db_session: Session) -> None:
        assert digest.whats_new(db_session)["budget"] == {
            "count": 0,
            "lines": [],
            "truncated": False,
        }

    def test_largest_overage_first_capped_and_one_line_per_category(
        self, clean_db: None, db_session: Session
    ) -> None:
        self._emit(db_session, "expenses.a", "over", actual="110.00")  # 10 over
        self._emit(db_session, "expenses.b", "projected_over", actual="90.00", scheduled="70.00")
        self._emit(db_session, "expenses.c", "over", actual="125.50")  # 25.50 over
        self._emit(db_session, "expenses.d", "over", actual="101.00")  # 1 over
        db_session.commit()
        # b goes over later: one line for it, at the over level.
        self._emit(db_session, "expenses.b", "over", actual="140.00")  # 40 over
        db_session.commit()
        section = digest.whats_new(db_session)["budget"]
        assert section["count"] == 4
        assert section["truncated"] is True
        assert len(section["lines"]) == digest.BUDGET_CAP
        assert [
            (line["category"], line["level"], line["overage"]) for line in section["lines"]
        ] == [
            ("expenses.b", "over", "40.00"),
            ("expenses.c", "over", "25.50"),
            ("expenses.a", "over", "10.00"),
        ]
        first = section["lines"][0]
        assert first["period"] == "2026-11" and first["budget"] == "100.00"
        assert first["actual"] == "140.00" and first["budget_id"] == "b"

    def test_lines_with_the_same_name_are_told_apart(
        self, world: TestClient, db_session: Session
    ) -> None:
        """#1726: each line's name, among the lines listed, as the budget
        chart composes it (decision 467). A category
        deleted since reads as its path's last part."""
        for name, path in (
            ("Auto", "expenses.auto"),
            ("Insurance", "expenses.auto.insurance"),
            ("Home", "expenses.home"),
            ("Insurance", "expenses.home.insurance"),
        ):
            resp = world.post(
                "/categories", json={"name": name, "type": "category_expense", "path": path}
            )
            assert resp.status_code == 201, resp.text
        self._emit(db_session, "expenses.auto.insurance", "over", actual="140.00")
        self._emit(db_session, "expenses.home.insurance", "over", actual="130.00")
        self._emit(db_session, "expenses.old_hobby", "over", actual="120.00")
        db_session.commit()
        lines = digest.whats_new(db_session)["budget"]["lines"]
        assert [(line["category"], line["name"]) for line in lines] == [
            ("expenses.auto.insurance", "Auto \u203a Insurance"),
            ("expenses.home.insurance", "Home \u203a Insurance"),
            ("expenses.old_hobby", "Old hobby"),
        ]

    def test_projected_overage_counts_the_bills_to_come(
        self, clean_db: None, db_session: Session
    ) -> None:
        self._emit(db_session, "expenses.b", "projected_over", actual="90.00", scheduled="70.00")
        db_session.commit()
        (line,) = digest.whats_new(db_session)["budget"]["lines"]
        assert line["overage"] == "60.00"
        assert line["scheduled_remaining"] == "70.00"

    def test_the_section_follows_the_cursor(self, clean_db: None, db_session: Session) -> None:
        self._emit(db_session, "expenses.a", "over", actual="110.00")
        db_session.commit()
        first = digest.whats_new(db_session)
        assert first["budget"]["count"] == 1
        again = digest.whats_new(db_session, since_cursor=first["cursor"])
        assert again["budget"]["count"] == 0
