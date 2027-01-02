"""An opt-in schedule follows actual payments and dates the person set."""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select

from purser import matching, webhooks
from purser.models import Match, Transaction
from purser.schedule_timing import window
from tests.conftest import ADMIN_SETUP, PinnedClock, reset_db, today
from tests.test_hand_entry_settlement import CHECKING, UTILITIES, _feed, _seed, _session


def _create(client: TestClient, first: date, **fields: Any) -> dict[str, Any]:
    response = client.post(
        "/schedules",
        json={
            "account": CHECKING,
            "category": UTILITIES,
            "amount": "-24.00",
            "payee": "Example Roastery",
            "rrule": "FREQ=WEEKLY;INTERVAL=4",
            "dtstart": first.isoformat(),
            "timing_varies": True,
            **fields,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _instances(client: TestClient, schedule: str) -> dict[str, dict[str, Any]]:
    detail = client.get(f"/schedules/{schedule}")
    assert detail.status_code == 200, detail.text
    return {row["occurrence_date"]: row for row in detail.json()["instances"]}


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    _seed(admin_client)


@pytest.mark.parametrize("offset", [-7, 12])
def test_receipt_moves_the_next_date_but_keeps_its_slot(
    seeded: None, client: TestClient, offset: int
) -> None:
    first = today() - timedelta(days=offset)
    next_slot = (first + timedelta(days=28)).isoformat()
    schedule = _create(client, first)
    assert schedule["timing_varies"] is True
    assert schedule["autopost_policy"] == "auto_post"
    assert schedule["timing_window"]["early_days"] == 14
    assert schedule["timing_window"]["late_days"] == 13

    _feed(amount="-24.00", payee="Example Roastery")
    result = client.post("/matching/run").json()
    assert result["auto_matched"] == 1, result
    rows = _instances(client, schedule["id"])
    assert first.isoformat() not in rows
    assert rows[next_slot]["date"] == (today() + timedelta(days=28)).isoformat()


def test_a_date_the_person_sets_counts_forward_and_reset_gives_it_back(
    seeded: None, client: TestClient
) -> None:
    first = today() + timedelta(days=7)
    schedule = _create(client, first)
    rows = _instances(client, schedule["id"])
    first_id = rows[first.isoformat()]["transaction_id"]
    next_slot = (first + timedelta(days=28)).isoformat()
    next_id = rows[next_slot]["transaction_id"]
    amount = client.patch(f"/transactions/{next_id}", json={"amount": "-25.00"})
    assert amount.status_code == 200, amount.text
    moved = first + timedelta(days=12)
    edit = client.patch(f"/transactions/{first_id}", json={"date": moved.isoformat()})
    assert edit.status_code == 200, edit.text
    assert (
        _instances(client, schedule["id"])[next_slot]["date"]
        == (moved + timedelta(days=28)).isoformat()
    )

    reset = client.post(f"/transactions/{first_id}/reset-instance")
    assert reset.status_code == 200, reset.text
    assert _instances(client, schedule["id"])[next_slot]["date"] == next_slot


def test_two_receipts_in_one_window_require_review(seeded: None, client: TestClient) -> None:
    first = today()
    schedule = _create(client, first)
    _feed(amount="-24.00", payee="Example Roastery", days_ago=2)
    _feed(amount="-24.00", payee="Example Roastery")
    result = client.post("/matching/run").json()
    assert result["auto_matched"] == 0, result
    assert result["proposed"] == 1, result
    assert first.isoformat() in _instances(client, schedule["id"])


def test_a_missed_cycle_is_late_and_does_not_take_the_next_payment(
    seeded: None, client: TestClient, pinned_clock: PinnedClock
) -> None:
    first = today()
    schedule = _create(client, first)
    first_id = _instances(client, schedule["id"])[first.isoformat()]["transaction_id"]
    pinned_clock.advance(timedelta(days=13))
    with _session() as session:
        assert matching.late_expected_count(session) == 0
        assert webhooks.emit_late_bills(session) == 0
    pinned_clock.advance(timedelta(days=1))
    with _session() as session:
        assert matching.late_expected_count(session) == 1
        assert webhooks.emit_late_bills(session) == 1
        assert webhooks.emit_late_bills(session) == 0
        session.commit()

    next_slot = first + timedelta(days=28)
    pinned_clock.advance(timedelta(days=14))
    _feed(amount="-24.00", payee="Example Roastery")
    result = client.post("/matching/run").json()
    assert result["auto_matched"] == 1, result
    remaining = _instances(client, schedule["id"])
    assert remaining[first.isoformat()]["transaction_id"] == first_id
    assert remaining[first.isoformat()]["overdue"]
    assert next_slot.isoformat() not in remaining


def test_preview_and_toggle_keep_the_ordinary_policy(seeded: None, client: TestClient) -> None:
    first = today()
    schedule = _create(client, first, date_type="estimated", match_days=2)
    request = {
        "account": CHECKING,
        "rrule": schedule["rrule"],
        "dtstart": first.isoformat(),
        "amount": "-24.00",
        "payee": "Example Roastery",
        "timing_varies": True,
        "schedule_id": schedule["id"],
    }
    preview = client.post("/schedules/match-preview", json=request)
    assert preview.status_code == 200, preview.text
    assert preview.json()["timing_window"] == schedule["timing_window"]
    url = f"/schedules/{schedule['id']}"
    label = client.patch(url, json={"memo": "Example note"})
    assert label.status_code == 200, label.text
    assert label.json()["timing_varies"] is True
    off = client.patch(url, json={"timing_varies": False})
    assert off.status_code == 200, off.text
    assert off.json()["timing_window"] is None
    assert off.json()["date_type"] == "estimated"
    assert off.json()["match_days"] == 2
    row = _instances(client, schedule["id"])[first.isoformat()]
    assert row["status"] == "pending"


@given(st.integers(min_value=1, max_value=60), st.integers(min_value=1, max_value=60))
def test_a_date_fits_at_most_one_window(left_gap: int, right_gap: int) -> None:
    middle = today()
    left = middle - timedelta(days=left_gap)
    right = middle + timedelta(days=right_gap)
    days = [left, middle, right]
    windows = [window("FREQ=MONTHLY", day, days) for day in days]
    for elapsed in range(-left_gap - 14, right_gap + 15):
        assert sum(item.includes(middle + timedelta(days=elapsed)) for item in windows) <= 1


def _forecast_cover(client: TestClient) -> tuple[list[tuple[str, str]], Decimal]:
    response = client.get("/forecast", params={"account": CHECKING, "days": 120})
    assert response.status_code == 200, response.text
    by_day = response.json()["days"]
    events = sorted(
        (event["occurrence_date"], day["date"])
        for day in by_day
        for event in day["events"]
        if event["schedule_id"] is not None
    )
    assert len({slot for slot, _ in events}) == len(events)
    return events, Decimal(by_day[-1]["balance"])


@settings(
    max_examples=8,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(st.integers(min_value=-14, max_value=13), st.booleans())
def test_each_purchase_settles_one_slot_and_the_forecast_counts_each_slot_once(
    migrated_engine: Engine, client: TestClient, offset: int, undo: bool
) -> None:
    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code in (200, 201)
    _seed(client)
    first = today() - timedelta(days=offset)
    schedule = _create(client, first)
    before = _forecast_cover(client)
    bank = _feed(amount="-24.00", payee="Example Roastery")
    assert client.post("/matching/run").json()["auto_matched"] == 1
    assert client.post("/matching/run").json()["auto_matched"] == 0
    with _session() as session:
        confirmed = session.execute(
            select(Transaction.occurrence_date, Match.id)
            .join(Match, Match.expected_id == Transaction.id)
            .where(Transaction.schedule_id == UUID(schedule["id"]), Match.state == "confirmed")
        ).all()
    [(slot, match)] = confirmed
    assert slot == first
    expected = [
        (
            (first + timedelta(days=28 * i)).isoformat(),
            (today() + timedelta(days=28 * i)).isoformat(),
        )
        for i in range(1, 5)
    ]
    assert _forecast_cover(client) == (expected, Decimal("-120"))
    assert client.post("/schedules/materialize").status_code == 200
    assert _forecast_cover(client) == (expected, Decimal("-120"))
    if undo:
        reopened = client.post(f"/matching/{match}/unmatch")
        assert reopened.status_code == 200, reopened.text
        assert _forecast_cover(client) == (before[0], before[1] - Decimal("24"))
        assert client.post("/matching/run").json()["auto_matched"] == 0, bank
