"""Timing across schedule edits, settlement revisions, and the payment reads."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from purser import schedule_timing, schedules
from tests.conftest import PinnedClock, today
from tests.test_hand_entry_settlement import CHECKING, _feed, _session
from tests.test_schedule_timing import _create, _forecast_cover, _instances
from tests.test_schedule_timing import seeded as seeded

FOUR_WEEKS = timedelta(days=28)


def _receipt(amount: str = "-24.00", **kwargs: Any) -> str:
    return _feed(amount=amount, payee="Example Roastery", **kwargs)


def _post(client: TestClient, path: str, **body: Any) -> dict[str, Any]:
    response = client.post(path, json=body or None)
    assert response.is_success, response.text
    return response.json()


def _patch(client: TestClient, path: str, **body: Any) -> dict[str, Any]:
    response = client.patch(path, json=body)
    assert response.is_success, response.text
    return response.json()


def _slot(client: TestClient, schedule: str, nominal: date) -> dict[str, Any]:
    return _instances(client, schedule)[nominal.isoformat()]


def _match(client: TestClient, occurrence: dict[str, Any], bank: str) -> str:
    return _post(
        client, "/matching/match", expected_id=occurrence["transaction_id"], posted_id=bank
    )["id"]


@pytest.mark.parametrize("release", ["unmatch", "review", "bank_drops_pending"])
def test_reopened_slot_follows_an_earlier_payment(
    seeded: None, client: TestClient, release: str
) -> None:
    first = today() + timedelta(days=7)
    following = first + FOUR_WEEKS
    schedule = _create(client, first)["id"]
    bank = _receipt("-25.00", status="pending" if release == "bank_drops_pending" else "posted")
    match = _match(client, _slot(client, schedule, following), bank)
    if release == "bank_drops_pending":
        from purser.feed import reconcile
        from purser.models import Transaction

        with _session() as session:
            pending = session.get_one(Transaction, UUID(bank))
            reconcile.void_pending(session, pending, successor=None)
            session.commit()
    else:
        _post(client, f"/matching/{match}/{release}")
    _match(client, _slot(client, schedule, first), _receipt())
    assert _slot(client, schedule, following)["date"] == (today() + FOUR_WEEKS).isoformat()


def test_reset_after_undo_clears_the_pinned_date(seeded: None, client: TestClient) -> None:
    first = today() + timedelta(days=7)
    schedule = _create(client, first)["id"]
    occurrence = _slot(client, schedule, first)
    tx = occurrence["transaction_id"]
    moved = (first + timedelta(days=9)).isoformat()
    _patch(client, f"/transactions/{tx}", date=moved)
    _post(client, f"/matching/{_match(client, occurrence, _receipt())}/unmatch")
    reopened = _slot(client, schedule, first)
    assert reopened["date"] == moved
    _post(client, f"/transactions/{reopened['transaction_id']}/reset-instance")
    assert _slot(client, schedule, first)["date"] == first.isoformat()


@pytest.mark.parametrize("edit", ["start", "cadence"])
def test_an_old_payment_does_not_move_the_new_rule(
    seeded: None, client: TestClient, edit: str
) -> None:
    old = today() - timedelta(days=12)
    schedule = _create(client, old)["id"]
    _match(client, _slot(client, schedule, old), _receipt())
    if edit == "start":
        start = today() + timedelta(days=20)
        change = {"dtstart": start.isoformat()}
    else:
        # Two weeks out on any day of the month: never due today, and the month
        # before it falls before the schedule starts.
        start = today() + timedelta(days=14)
        change = {"rrule": f"FREQ=MONTHLY;BYMONTHDAY={start.day}"}
    result = _patch(client, f"/schedules/{schedule}", **change)
    assert result["next_due"] == start.isoformat()


def test_a_payment_in_the_edited_rule_still_moves_the_next_date(
    seeded: None, client: TestClient, pinned_clock: PinnedClock
) -> None:
    pinned_clock.set(datetime(2026, 12, 29, 12, tzinfo=UTC))
    first = date(2026, 12, 22)
    schedule = _create(client, first)["id"]
    _match(client, _slot(client, schedule, first), _receipt())

    result = _patch(client, f"/schedules/{schedule}", rrule="FREQ=MONTHLY;BYMONTHDAY=22")

    assert result["next_due"] == "2027-01-29"
    assert _slot(client, schedule, date(2027, 1, 22))["date"] == "2027-01-29"


@pytest.mark.parametrize("interval", [1, 2])
@pytest.mark.parametrize("extra", ["-24.00", "-9.50"])
def test_an_extra_purchase_does_not_hide_the_next_cycle(
    seeded: None, client: TestClient, interval: int, extra: str
) -> None:
    first = today()
    schedule = _create(client, first, rrule=f"FREQ=WEEKLY;INTERVAL={interval}")["id"]
    _match(client, _slot(client, schedule, first), _receipt())
    before, _ = _forecast_cover(client)
    _receipt(extra)
    assert _post(client, "/matching/run")["proposed"] == 0
    assert _forecast_cover(client)[0] == before


@pytest.mark.parametrize("state", ["estimated", "confirmed"])
@pytest.mark.parametrize("legacy", [False, True])
def test_certainty_date_chosen_before_enabling_is_an_anchor(
    seeded: None, client: TestClient, state: str, legacy: bool
) -> None:
    first = today() + timedelta(days=7)
    schedule = _create(client, first, timing_varies=False)["id"]
    tx = _slot(client, schedule, first)["transaction_id"]
    moved = first + timedelta(days=9)
    _patch(
        client,
        f"/schedules/instances/{tx}/certainty",
        date={
            "state": state,
            "source": "user",
            "as_of": today().isoformat(),
            "note": "Date given with the order",
            "value": moved.isoformat(),
        },
    )
    if legacy:
        from purser.models import InstanceCertainty

        with _session() as session:
            row = session.get_one(InstanceCertainty, UUID(tx))
            row.history = [
                {**item, "reason": "certainty_update"}
                if item["reason"] == "date_override"
                else item
                for item in row.history
            ]
            session.commit()
    _patch(client, f"/schedules/{schedule}", timing_varies=True)
    assert _slot(client, schedule, first)["date"] == moved.isoformat()
    assert _slot(client, schedule, first + FOUR_WEEKS)["date"] == (moved + FOUR_WEEKS).isoformat()


@pytest.mark.parametrize("state", ["estimated", "confirmed"])
def test_annotating_a_moved_date_does_not_anchor_following_dates(
    seeded: None, client: TestClient, state: str
) -> None:
    first = today() + timedelta(days=7)
    second = first + FOUR_WEEKS
    third = second + FOUR_WEEKS
    schedule = _create(client, first)["id"]
    tx = _slot(client, schedule, second)["transaction_id"]
    _patch(client, f"/transactions/{tx}", amount="-25.00")
    match = _match(client, _slot(client, schedule, first), _receipt())
    moved = (today() + FOUR_WEEKS).isoformat()
    assert _slot(client, schedule, second)["date"] == moved
    _patch(
        client,
        f"/schedules/instances/{tx}/certainty",
        date={"state": state, "source": "user", "as_of": today().isoformat(), "note": "From order"},
    )

    _post(client, f"/matching/{match}/unmatch")

    expected = moved if state == "confirmed" else second.isoformat()
    assert _slot(client, schedule, second)["date"] == expected
    assert _slot(client, schedule, third)["date"] == third.isoformat()


def _advance_to(client: TestClient, pinned_clock: PinnedClock, day: date) -> None:
    while today() < day:
        pinned_clock.advance(min(timedelta(days=9), day - today()))
        _post(client, "/schedules/materialize")


def test_match_preview_includes_settled_dates_in_its_history(
    seeded: None, client: TestClient, pinned_clock: PinnedClock
) -> None:
    pinned_clock.set(datetime(2026, 12, 29, 12, tzinfo=UTC))
    first = due = today()
    rrule = "FREQ=MONTHLY;INTERVAL=2"
    schedule = _create(client, first, rrule=rrule)["id"]
    for _ in range(5):
        _advance_to(client, pinned_clock, due + timedelta(days=13))
        _receipt()
        assert _post(client, "/matching/run")["auto_matched"] == 1
        due = date.fromisoformat(client.get(f"/schedules/{schedule}").json()["next_due"])

    preview = _post(
        client,
        "/schedules/match-preview",
        account=CHECKING,
        rrule=rrule,
        dtstart=first.isoformat(),
        amount="-24.00",
        payee="Example Roastery",
        timing_varies=True,
        schedule_id=schedule,
    )

    assert (preview["scanned"], preview["matched"]) == (3, 3)


@pytest.mark.parametrize("limit", ["count", "until"])
def test_skipping_the_last_shifted_payment_finishes_the_schedule(
    seeded: None, client: TestClient, pinned_clock: PinnedClock, limit: str
) -> None:
    first = due = today()
    last = first + 3 * FOUR_WEEKS
    end = "COUNT=4" if limit == "count" else f"UNTIL={last:%Y%m%d}"
    schedule = _create(client, first, rrule=f"FREQ=WEEKLY;INTERVAL=4;{end}")["id"]
    for _ in range(3):
        _advance_to(client, pinned_clock, due + timedelta(days=13))
        _receipt()
        assert _post(client, "/matching/run")["auto_matched"] == 1
        due = today() + FOUR_WEEKS
    _advance_to(client, pinned_clock, today() + timedelta(days=20))
    occurrence = _slot(client, schedule, last)
    assert occurrence["date"] == due.isoformat()

    _post(client, f"/expected/{occurrence['transaction_id']}/skip")

    detail = client.get(f"/schedules/{schedule}").json()
    assert (detail["status"], detail["next_due"]) == ("ended", None)


def test_turning_timing_off_does_not_backdate_a_coming_payment(
    seeded: None, client: TestClient, pinned_clock: PinnedClock
) -> None:
    first = today()
    schedule = _create(client, first)["id"]
    for index in range(2):
        pinned_clock.advance(timedelta(days=12 if index == 0 else 40))
        _post(client, "/schedules/materialize")
        _match(client, _slot(client, schedule, first + index * FOUR_WEEKS), _receipt())
    pinned_clock.advance(timedelta(days=12))
    recent = first + 2 * FOUR_WEEKS
    upcoming = _slot(client, schedule, recent)["date"]
    assert recent < today() < date.fromisoformat(upcoming)
    _patch(client, f"/schedules/{schedule}", timing_varies=False)
    row = _slot(client, schedule, recent)
    assert (row["date"], row["status"]) == (upcoming, "expected")
    later = recent + FOUR_WEEKS
    assert _slot(client, schedule, later)["date"] == later.isoformat()


def test_forecast_overdue_waits_through_the_matching_window(
    seeded: None, client: TestClient, pinned_clock: PinnedClock
) -> None:
    first = today()
    owner = _create(client, first)["account_id"]
    for days, overdue in ((13, False), (1, True)):
        pinned_clock.advance(timedelta(days=days))
        response = client.get("/forecast", params={"account": CHECKING, "days": 3})
        assert response.is_success, response.text
        (item,) = response.json()["days"][0]["events"]
        assert item["occurrence_date"] == first.isoformat()
        assert item["overdue"] is overdue
        chart = client.get(
            f"/accounts/{owner}/charts/balance", params={"history": "off", "forecast": 3}
        )
        assert chart.is_success, chart.text
        (marker,) = [event for point in chart.json()["points"] for event in (point["events"] or [])]
        assert marker["overdue"] is overdue


def test_find_payment_uses_the_inclusive_asymmetric_window(
    seeded: None, client: TestClient, pinned_clock: PinnedClock
) -> None:
    first = today()
    schedule = _create(client, first)["id"]
    tx = _slot(client, schedule, first)["transaction_id"]
    pinned_clock.advance(timedelta(days=15))
    outside = _receipt(days_ago=1)
    inside = _receipt(days_ago=2)
    answer = client.get(f"/expected/{tx}/candidates", params={"days": 30})
    assert answer.is_success, answer.text
    rows = {row["transaction_id"]: row for row in answer.json()["rows"]}
    assert rows[inside]["in_automatic_window"] is True
    assert rows[outside]["in_automatic_window"] is False
    initial = client.get(f"/expected/{tx}/candidates").json()
    assert initial["automatic_days"] == initial["days"] == 14
    assert {row["transaction_id"] for row in initial["rows"]} == {inside}


def test_matching_reuses_the_timeline_on_both_sides(
    seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(3):
        _create(client, today(), rrule="FREQ=WEEKLY", memo=f"Order {index}")
    _receipt()
    calls = []
    original = schedule_timing.load

    def tracked(*args: Any, **kwargs: Any) -> Any:
        calls.extend(schedule.id for schedule in args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(schedule_timing, "load", tracked)
    _post(client, "/matching/run")
    assert len(calls) == len(set(calls)) == 3


def test_posting_matched_pending_by_hand_reflows_immediately(
    seeded: None, client: TestClient
) -> None:
    first = today() + timedelta(days=7)
    schedule = _create(client, first)["id"]
    bank = _receipt(status="pending")
    _match(client, _slot(client, schedule, first), bank)
    _post(client, f"/transactions/{bank}/post")
    assert _slot(client, schedule, first + FOUR_WEEKS)["date"] == (today() + FOUR_WEEKS).isoformat()


def test_live_posted_revision_is_the_anchor_until_void(seeded: None, client: TestClient) -> None:
    first = today()
    next_slot = first + FOUR_WEEKS
    schedule = _create(client, first)["id"]
    tx = _slot(client, schedule, first)["transaction_id"]
    _post(client, f"/transactions/{tx}/post")
    moved = first - timedelta(days=4)
    _patch(client, f"/transactions/{tx}", date=moved.isoformat())
    assert _slot(client, schedule, next_slot)["date"] == (moved + FOUR_WEEKS).isoformat()
    _post(client, "/schedules/materialize")
    assert _slot(client, schedule, next_slot)["date"] == (moved + FOUR_WEEKS).isoformat()
    _post(client, f"/transactions/{tx}/void")
    assert _slot(client, schedule, next_slot)["date"] == next_slot.isoformat()


def test_materialization_window_uses_due_dates(
    seeded: None, client: TestClient, pinned_clock: PinnedClock
) -> None:
    first = today() + timedelta(days=12)
    schedule = _create(client, first)["id"]
    for index in range(4):
        if index:
            pinned_clock.advance(timedelta(days=16))
        _post(client, "/schedules/materialize")
        _match(client, _slot(client, schedule, first + index * FOUR_WEEKS), _receipt())
    _post(client, "/schedules/materialize")
    before = _instances(client, schedule)
    with _session() as session:
        schedules.apply_window(session, actor_token_id=None)
        session.commit()
    assert _instances(client, schedule) == before


def test_projected_certainty_follows_a_future_due_date_on_an_old_slot(
    seeded: None, client: TestClient, pinned_clock: PinnedClock
) -> None:
    first = today()
    schedule = _create(client, first)["id"]
    occurrence = _slot(client, schedule, first)
    pinned_clock.advance(timedelta(days=140))
    _match(client, occurrence, _receipt())
    nominal = first + 3 * FOUR_WEEKS
    assert nominal < today()
    assert nominal.isoformat() not in _instances(client, schedule)
    response = client.get(f"/schedules/{schedule}/occurrences/{nominal.isoformat()}/certainty")
    assert response.is_success, response.text
    assert response.json()["date"]["value"] == (today() + 3 * FOUR_WEEKS).isoformat()


@pytest.mark.parametrize("change", ["enable", "edit", "resume"])
def test_only_create_can_open_a_recent_past_start(
    seeded: None, client: TestClient, change: str
) -> None:
    first = today() - timedelta(days=10)
    schedule = _create(client, first, timing_varies=change == "resume")["id"]
    url = f"/schedules/{schedule}"
    if change == "resume":
        _post(client, f"{url}/pause")
        _post(client, f"{url}/resume")
    elif change == "edit":
        _patch(client, url, rrule="FREQ=WEEKLY;INTERVAL=2", timing_varies=True)
    else:
        _patch(client, url, timing_varies=True)
    assert all(
        date.fromisoformat(row["date"]) >= today() for row in _instances(client, schedule).values()
    )


def test_feed_replacement_reflows_from_the_posted_date(
    seeded: None, client: TestClient, pinned_clock: PinnedClock
) -> None:
    from purser.feed import reconcile
    from purser.models import Transaction

    first = today() + timedelta(days=7)
    following = first + FOUR_WEEKS
    schedule = _create(client, first)["id"]
    bank = _receipt(status="pending")
    _match(client, _slot(client, schedule, first), bank)
    assert _slot(client, schedule, following)["date"] == following.isoformat()
    pinned_clock.advance(timedelta(days=1))
    posted = _receipt()
    with _session() as session:
        pending_row = session.get_one(Transaction, UUID(bank))
        posted_row = session.get_one(Transaction, UUID(posted))
        reconcile.void_pending(session, pending_row, successor=posted_row)
        session.commit()
    assert _slot(client, schedule, following)["date"] == (today() + FOUR_WEEKS).isoformat()


def test_recommend_asks_before_a_varying_payment_moves_the_series(
    seeded: None, client: TestClient
) -> None:
    first = today() + timedelta(days=7)
    schedule = _create(client, first)["id"]
    response = client.put("/config", json={"auto_match": "recommend"})
    assert response.is_success, response.text
    _receipt()
    stats = _post(client, "/matching/run")
    assert stats["auto_matched"] == 0 and stats["proposed"] == 1
    following = first + FOUR_WEEKS
    assert _slot(client, schedule, following)["date"] == following.isoformat()


def test_concurrent_matching_settles_a_varying_slot_once(
    seeded: None, client: TestClient, migrated_engine: Engine
) -> None:
    from sqlalchemy import func, select

    from purser import matching
    from purser.models import Match
    from tests.test_matching_concurrency import _race

    first = today() + timedelta(days=7)
    schedule = _create(client, first)["id"]
    _receipt()
    _, errors = _race(migrated_engine, matching.run_matching, matching.run_matching)
    assert not errors
    with _session() as session:
        assert (
            session.scalar(
                select(func.count()).select_from(Match).where(Match.state == "confirmed")
            )
            == 1
        )
    assert _slot(client, schedule, first + FOUR_WEEKS)["date"] == (today() + FOUR_WEEKS).isoformat()


def test_varying_split_schedule_keeps_its_lines_in_matching_and_forecast(
    seeded: None, client: TestClient
) -> None:
    from decimal import Decimal

    from tests.test_hand_entry_settlement import DINING, UTILITIES
    from tests.test_schedule_lines import _lines_of

    first = today() + timedelta(days=7)
    schedule = _create(
        client,
        first,
        lines=[
            {"category": UTILITIES, "amount": "-15.00"},
            {"category": DINING, "amount": "-9.00"},
        ],
    )["id"]
    bank = _receipt()
    stats = _post(client, "/matching/run")
    assert stats["auto_matched"] == 1
    assert _lines_of(client, bank) == [(UTILITIES, Decimal("-15")), (DINING, Decimal("-9"))]
    assert _slot(client, schedule, first + FOUR_WEEKS)["date"] == (today() + FOUR_WEEKS).isoformat()


def test_payment_can_move_a_projected_slot_into_the_recent_past(
    seeded: None, client: TestClient
) -> None:
    first = today() + timedelta(days=1)
    schedule = _create(client, first)["id"]
    matched_slot = first + 2 * FOUR_WEEKS
    projected_slot = matched_slot + FOUR_WEEKS
    assert projected_slot.isoformat() not in _instances(client, schedule)
    _match(client, _slot(client, schedule, matched_slot), _receipt(days_ago=33))
    projected = _slot(client, schedule, projected_slot)
    assert projected["date"] == (today() - timedelta(days=5)).isoformat()
    assert projected["overdue"]
