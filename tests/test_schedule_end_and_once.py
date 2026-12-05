"""A schedule's end date (#1116) and a one-time schedule (#1117), decision 211.

``ends_on`` is the rule's UNTIL, read and written as a date; ``once`` is the
rule ``FREQ=DAILY;COUNT=1`` (any COUNT=1 rule reads as once). A schedule
whose rule has nothing left to come and no open instance is finished.

Synthetic data only; dates come from the pinned clock (#533). Money is
Decimal everywhere (guardrail 1).
"""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import Engine, text

from purser.core import forecasting as core_forecasting
from tests.conftest import PinnedClock, today
from tests.test_mcp import LiveServer, _mcp_call, live_server, seeded_tokens  # noqa: F401

CHECKING = "assets.checking"
HOUSING = "expenses.housing"


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    admin_client.post("/accounts", json={"name": "Checking", "type": "checking", "path": CHECKING})
    admin_client.post(
        "/categories", json={"name": "Housing", "type": "category_expense", "path": HOUSING}
    )


def _create(client: TestClient, **body: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "account": CHECKING,
        "amount": "-100.00",
        "category": HOUSING,
        "payee": "Example Lender",
        **body,
    }
    resp = client.post("/schedules", json=payload)
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


def _instances(client: TestClient, sid: str) -> list[dict[str, Any]]:
    return list(client.get(f"/schedules/{sid}").json()["instances"])


def _dates(client: TestClient, sid: str) -> list[str]:
    return [i["date"] for i in _instances(client, sid)]


# ---------------------------------------------------------------------------
# The rule helpers (pure)
# ---------------------------------------------------------------------------


class TestRuleHelpers:
    def test_ends_on_is_the_until_date_and_its_day_happens(self) -> None:
        start = date(2027, 1, 2)
        for until in ("20270402", "20270402T000000Z", "20270402T235959Z"):
            rule = f"FREQ=MONTHLY;BYMONTHDAY=2;UNTIL={until}"
            assert core_forecasting.rule_until(rule) == date(2027, 4, 2)
            got = core_forecasting.expand_rrule(
                rule, dtstart=start, start=start, end=date(2027, 12, 31)
            )
            # The boundary day itself happens; nothing after it.
            assert got == [date(2027, 1, 2), date(2027, 2, 2), date(2027, 3, 2), date(2027, 4, 2)]

    def test_with_until_keeps_the_rest_and_replaces_a_count(self) -> None:
        rule = "FREQ=MONTHLY;COUNT=12;BYMONTHDAY=2\nEXDATE:20270302T000000\nRDATE:20270315T000000"
        ended = core_forecasting.with_until(rule, date(2027, 6, 2))
        assert ended == (
            "FREQ=MONTHLY;BYMONTHDAY=2;UNTIL=20270602\nEXDATE:20270302T000000\nRDATE:20270315T000000"
        )
        assert core_forecasting.rule_until(ended) == date(2027, 6, 2)
        moved = core_forecasting.with_until(ended, date(2027, 5, 2))
        assert core_forecasting.rule_until(moved) == date(2027, 5, 2)
        assert moved.count("UNTIL=") == 1
        cleared = core_forecasting.with_until(moved, None)
        assert cleared == "FREQ=MONTHLY;BYMONTHDAY=2\nEXDATE:20270302T000000\nRDATE:20270315T000000"
        assert core_forecasting.rule_until(cleared) is None

    def test_once_reads_from_any_count_of_one(self) -> None:
        for rule in ("FREQ=DAILY;COUNT=1", "FREQ=MONTHLY;BYMONTHDAY=9;COUNT=1"):
            assert core_forecasting.is_once(rule)
            assert core_forecasting.cadence_label(rule) == "once"
            assert core_forecasting.monthly_equivalent(rule, Decimal("-500.00")) == Decimal("0")
        assert not core_forecasting.is_once("FREQ=MONTHLY;COUNT=12")
        assert core_forecasting.cadence_label("FREQ=MONTHLY;UNTIL=20261231") == (
            "monthly until 2026-12-31"
        )

    def test_a_rule_with_extra_lines_reads_its_parameters(self) -> None:
        rule = "FREQ=MONTHLY;INTERVAL=2\nEXDATE:20270102T000000"
        assert core_forecasting.cadence_label(rule) == "every 2 months"

    @given(
        day=st.integers(min_value=1, max_value=28),
        months=st.integers(min_value=0, max_value=30),
        count=st.one_of(st.none(), st.integers(min_value=1, max_value=40)),
    )
    def test_an_end_bounds_the_rule_and_nothing_else_moves(
        self, day: int, months: int, count: int | None
    ) -> None:
        start = date(2027, 1, day)
        year, month = divmod(months, 12)
        end = date(2027 + year, 1 + month, day)
        rule = f"FREQ=MONTHLY;BYMONTHDAY={day}" + (f";COUNT={count}" if count else "")
        ended = core_forecasting.with_until(rule, end)
        assert core_forecasting.rule_until(ended) == end
        got = core_forecasting.expand_rrule(
            ended, dtstart=start, start=start, end=date(2030, 12, 31)
        )
        assert got[-1] == end  # the end day happens
        assert len(got) == months + 1
        assert core_forecasting.with_until(ended, None) == f"FREQ=MONTHLY;BYMONTHDAY={day}"


# ---------------------------------------------------------------------------
# Ends on (#1116)
# ---------------------------------------------------------------------------


class TestEndsOn:
    def test_create_with_an_end_makes_no_instance_after_it(
        self, seeded: None, client: TestClient
    ) -> None:
        start = today()
        end = start + timedelta(days=14)
        made = _create(
            client, rrule="FREQ=WEEKLY", dtstart=start.isoformat(), ends_on=end.isoformat()
        )
        assert made["ends_on"] == end.isoformat()
        assert made["once"] is False
        assert core_forecasting.rule_until(made["rrule"]) == end
        assert _dates(client, made["id"]) == [
            start.isoformat(),
            (start + timedelta(days=7)).isoformat(),
            end.isoformat(),
        ]
        listed = client.get("/schedules").json()
        assert listed[0]["ends_on"] == end.isoformat()

    def test_setting_an_end_drops_later_instances_and_keeps_late_ones(
        self, seeded: None, client: TestClient, pinned_clock: PinnedClock
    ) -> None:
        start = today()
        made = _create(client, rrule="FREQ=WEEKLY", dtstart=start.isoformat())
        before = _instances(client, made["id"])
        assert len(before) >= 8
        # A week on, the first occurrence is late: still waiting for its bank row.
        pinned_clock.advance(timedelta(days=7))
        end = start + timedelta(days=14)
        resp = client.patch(f"/schedules/{made['id']}", json={"ends_on": end.isoformat()})
        assert resp.status_code == 200, resp.text
        assert resp.json()["ends_on"] == end.isoformat()
        assert resp.json()["status"] == "active"
        kept = _instances(client, made["id"])
        assert [i["date"] for i in kept] == [
            start.isoformat(),
            (start + timedelta(days=7)).isoformat(),
            end.isoformat(),
        ]
        assert kept[0]["overdue"] is True
        # The dropped ones were voided and their slots released (the rule-edit path).
        dropped = {i["transaction_id"] for i in before} - {i["transaction_id"] for i in kept}
        for tx_id in dropped:
            row = client.get(f"/transactions/{tx_id}").json()
            assert row["status"] == "void"

    def test_moving_and_removing_the_end_keep_extra_dates(
        self, seeded: None, client: TestClient
    ) -> None:
        start = today()
        skip = start + timedelta(days=7)
        extra = start + timedelta(days=10)
        rule = f"FREQ=WEEKLY;COUNT=20\nEXDATE:{skip:%Y%m%d}T000000\nRDATE:{extra:%Y%m%d}T000000"
        made = _create(client, rrule=rule, dtstart=start.isoformat())
        assert made["ends_on"] is None
        end = start + timedelta(days=21)
        sid = made["id"]
        ended = client.patch(f"/schedules/{sid}", json={"ends_on": end.isoformat()}).json()
        assert "COUNT" not in ended["rrule"]  # an end replaces a count (RFC 5545)
        assert f"EXDATE:{skip:%Y%m%d}T000000" in ended["rrule"]
        assert f"RDATE:{extra:%Y%m%d}T000000" in ended["rrule"]
        assert _dates(client, sid) == [
            start.isoformat(),
            extra.isoformat(),
            (start + timedelta(days=14)).isoformat(),
            end.isoformat(),
        ]
        # An edit that does not send ends_on keeps it.
        kept = client.patch(f"/schedules/{sid}", json={"amount": "-110.00"}).json()
        assert kept["ends_on"] == end.isoformat()
        assert kept["rrule"] == ended["rrule"]
        # null removes it; the extra dates stay.
        opened = client.patch(f"/schedules/{sid}", json={"ends_on": None}).json()
        assert opened["ends_on"] is None
        assert "UNTIL" not in opened["rrule"] and "EXDATE" in opened["rrule"]
        assert len(_dates(client, sid)) > 4

    def test_an_end_with_a_sent_rule_ends_that_rule(self, seeded: None, client: TestClient) -> None:
        start = today()
        made = _create(client, rrule="FREQ=WEEKLY", dtstart=start.isoformat())
        end = start + timedelta(days=60)
        resp = client.patch(
            f"/schedules/{made['id']}",
            json={"rrule": "FREQ=MONTHLY;UNTIL=20991231", "ends_on": end.isoformat()},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["rrule"] == f"FREQ=MONTHLY;UNTIL={end:%Y%m%d}"

    def test_an_end_before_the_start_is_refused(self, seeded: None, client: TestClient) -> None:
        start = today()
        resp = client.post(
            "/schedules",
            json={
                "account": CHECKING,
                "amount": "-100.00",
                "category": HOUSING,
                "payee": "Example Lender",
                "rrule": "FREQ=WEEKLY",
                "dtstart": start.isoformat(),
                "ends_on": (start - timedelta(days=1)).isoformat(),
            },
        )
        assert resp.status_code == 422
        assert "before dtstart" in resp.json()["detail"]

    def test_the_forecast_counts_nothing_after_the_end(
        self, seeded: None, client: TestClient
    ) -> None:
        start = today()
        # Beyond the 60-day materialization horizon the forecast projects the rule.
        end = start + timedelta(days=120)
        _create(client, rrule="FREQ=WEEKLY", dtstart=start.isoformat(), ends_on=end.isoformat())
        fc = client.get("/forecast", params={"account": CHECKING, "days": 365}).json()
        dated = [
            d["date"] for d in fc["days"] for e in d["events"] if e["label"] == "Example Lender"
        ]
        # Day 119 is the last weekly occurrence on or before day 120.
        assert dated and max(dated) == (start + timedelta(days=119)).isoformat()
        assert len(dated) == 18


# ---------------------------------------------------------------------------
# Once (#1117)
# ---------------------------------------------------------------------------


class TestOnce:
    def test_one_instance_on_its_date_and_counted_once(
        self, seeded: None, client: TestClient
    ) -> None:
        on = today() + timedelta(days=10)
        made = _create(client, once=True, dtstart=on.isoformat(), amount="-2500.00")
        assert made["once"] is True
        assert made["rrule"] == "FREQ=DAILY;COUNT=1"
        assert made["ends_on"] is None
        assert made["next_due"] == on.isoformat()
        assert _dates(client, made["id"]) == [on.isoformat()]
        fc = client.get("/forecast", params={"account": CHECKING, "days": 365}).json()
        events = [e for d in fc["days"] for e in d["events"] if e["label"] == "Example Lender"]
        assert len(events) == 1 and Decimal(events[0]["amount"]) == Decimal("-2500.00")

    def test_beyond_the_horizon_it_is_projected_once(
        self, seeded: None, client: TestClient
    ) -> None:
        on = today() + timedelta(days=200)
        made = _create(client, once=True, dtstart=on.isoformat())
        assert made["status"] == "active" and _instances(client, made["id"]) == []
        fc = client.get("/forecast", params={"account": CHECKING, "days": 365}).json()
        events = [
            (d["date"], e)
            for d in fc["days"]
            for e in d["events"]
            if e["label"] == "Example Lender"
        ]
        assert [(day, e["projected"]) for day, e in events] == [(on.isoformat(), True)]

    def test_settled_it_is_finished_and_makes_nothing_more(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        on = today()
        made = _create(client, once=True, dtstart=on.isoformat())
        (instance,) = _instances(client, made["id"])
        created = client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": HOUSING,
                "amount": "-100.00",
                "date": on.isoformat(),
                "payee": "Example Lender",
                "status": "posted",
            },
        )
        assert created.status_code == 201, created.text
        bank = created.json()
        resp = client.post(
            "/matching/match",
            json={"expected_id": instance["transaction_id"], "posted_id": bank["id"]},
        )
        assert resp.status_code == 200, resp.text
        after = client.get(f"/schedules/{made['id']}").json()
        assert (after["status"], after["next_due"]) == ("ended", None)
        assert after["ended_at"] is not None
        assert [i["transaction_id"] for i in after["matched_instances"]] == [
            instance["transaction_id"]
        ]
        assert client.get("/schedules", params={"status": "active"}).json() == []
        client.post("/schedules/materialize")
        assert _instances(client, made["id"]) == []
        audit = client.get("/audit", params={"action": "schedule.ended"}).json()["items"]
        assert [a["before_after"]["after"] for a in audit] == [
            {"status": "ended", "reason": "finished"}
        ]

    def test_skipped_it_is_finished(self, seeded: None, client: TestClient) -> None:
        made = _create(client, once=True, dtstart=today().isoformat())
        (instance,) = _instances(client, made["id"])
        resp = client.post(f"/transactions/{instance['transaction_id']}/void")
        assert resp.status_code == 200, resp.text
        assert client.get(f"/schedules/{made['id']}").json()["status"] == "ended"

    def test_skipped_before_its_day_it_is_finished(self, seeded: None, client: TestClient) -> None:
        made = _create(client, once=True, dtstart=(today() + timedelta(days=10)).isoformat())
        (instance,) = _instances(client, made["id"])
        client.post(f"/transactions/{instance['transaction_id']}/void")
        assert client.get(f"/schedules/{made['id']}").json()["status"] == "ended"

    def test_a_late_instance_keeps_it_active_until_it_settles(
        self, seeded: None, client: TestClient, pinned_clock: PinnedClock
    ) -> None:
        on = today()
        made = _create(client, once=True, dtstart=on.isoformat())
        pinned_clock.advance(timedelta(days=5))
        client.post("/schedules/materialize")
        detail = client.get(f"/schedules/{made['id']}").json()
        assert detail["status"] == "active"
        (late,) = detail["instances"]
        assert late["overdue"] is True
        assert detail["next_due"] == on.isoformat()
        client.post(f"/transactions/{late['transaction_id']}/void")
        assert client.get(f"/schedules/{made['id']}").json()["status"] == "ended"

    def test_dated_before_today_it_waits_as_a_late_instance(
        self, seeded: None, client: TestClient
    ) -> None:
        on = today() - timedelta(days=3)
        made = _create(client, once=True, dtstart=on.isoformat())
        assert made["status"] == "active"
        (late,) = _instances(client, made["id"])
        assert (late["date"], late["overdue"]) == (on.isoformat(), True)
        assert made["next_due"] == on.isoformat()
        # The forecast counts it as any overdue bill, landing today.
        fc = client.get("/forecast", params={"account": CHECKING, "days": 30}).json()
        events = [e for d in fc["days"] for e in d["events"] if e["label"] == "Example Lender"]
        assert len(events) == 1 and events[0]["overdue"] is True
        # Needs attention lists it as late.
        unmatched = client.get("/matching/unmatched", params={"direction": "expected"}).json()
        (row,) = [r for r in unmatched if r["transaction_id"] == late["transaction_id"]]
        assert row["late"] is True
        created = client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": HOUSING,
                "amount": "-100.00",
                "date": on.isoformat(),
                "payee": "Example Lender",
                "status": "posted",
            },
        )
        assert created.status_code == 201, created.text
        resp = client.post(
            "/matching/match",
            json={"expected_id": late["transaction_id"], "posted_id": created.json()["id"]},
        )
        assert resp.status_code == 200, resp.text
        assert client.get(f"/schedules/{made['id']}").json()["status"] == "ended"

    def test_an_existing_count_of_one_reads_as_once(self, seeded: None, client: TestClient) -> None:
        on = today() + timedelta(days=3)
        made = _create(client, rrule="FREQ=MONTHLY;COUNT=1", dtstart=on.isoformat())
        assert made["once"] is True
        assert _dates(client, made["id"]) == [on.isoformat()]

    def test_an_edit_makes_a_schedule_once(self, seeded: None, client: TestClient) -> None:
        start = today()
        made = _create(client, rrule="FREQ=WEEKLY", dtstart=start.isoformat())
        on = start + timedelta(days=3)
        resp = client.patch(
            f"/schedules/{made['id']}", json={"once": True, "dtstart": on.isoformat()}
        )
        assert resp.status_code == 200, resp.text
        assert (resp.json()["once"], resp.json()["rrule"]) == (True, "FREQ=DAILY;COUNT=1")
        assert [i["date"] for i in resp.json()["instances"]] == [on.isoformat()]

    def test_an_edit_to_once_needs_its_date(self, seeded: None, client: TestClient) -> None:
        made = _create(client, rrule="FREQ=WEEKLY", dtstart=today().isoformat())
        resp = client.patch(f"/schedules/{made['id']}", json={"once": True})
        assert resp.status_code == 422
        assert "needs dtstart" in resp.json()["detail"]
        assert client.get(f"/schedules/{made['id']}").json()["once"] is False

    @pytest.mark.parametrize(
        ("body", "message"),
        [
            ({"once": True, "rrule": "FREQ=MONTHLY"}, "not both"),
            ({"once": True, "ends_on": "2099-01-01"}, "no ends_on"),
            ({"once": True}, "needs dtstart"),
            ({}, "send rrule"),
        ],
    )
    def test_contradictory_requests_are_refused(
        self, seeded: None, client: TestClient, body: dict[str, Any], message: str
    ) -> None:
        if message != "needs dtstart":
            body = {**body, "dtstart": today().isoformat()}
        resp = client.post(
            "/schedules",
            json={
                "account": CHECKING,
                "amount": "-100.00",
                "category": HOUSING,
                "payee": "Example Lender",
                **body,
            },
        )
        assert resp.status_code == 422, resp.text
        assert message in resp.json()["detail"]

    def test_an_end_on_a_one_time_schedule_is_refused(
        self, seeded: None, client: TestClient
    ) -> None:
        made = _create(client, once=True, dtstart=(today() + timedelta(days=3)).isoformat())
        resp = client.patch(
            f"/schedules/{made['id']}",
            json={"ends_on": (today() + timedelta(days=30)).isoformat()},
        )
        assert resp.status_code == 422
        assert "no ends_on" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# A finished schedule (both issues)
# ---------------------------------------------------------------------------


class TestFinished:
    def test_an_end_that_passes_finishes_the_schedule(
        self, seeded: None, client: TestClient, pinned_clock: PinnedClock
    ) -> None:
        start = today()
        made = _create(
            client,
            rrule="FREQ=WEEKLY",
            dtstart=start.isoformat(),
            ends_on=(start + timedelta(days=7)).isoformat(),
        )
        for inst in _instances(client, made["id"]):
            client.post(f"/transactions/{inst['transaction_id']}/void")
        # Both occurrences skipped, the later one before its day: nothing is
        # left to come, so the schedule is done.
        assert client.get(f"/schedules/{made['id']}").json()["status"] == "ended"

    def test_upgrade_a_rule_that_ran_out_long_ago_finishes_at_the_next_pass(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        start = today() + timedelta(days=200)
        made = _create(client, rrule="FREQ=MONTHLY", dtstart=start.isoformat())
        # An existing schedule whose UNTIL passed before this release.
        with migrated_engine.begin() as conn:
            conn.execute(
                text("UPDATE schedules SET rrule = :r, dtstart = :d WHERE id = :id"),
                {
                    "r": f"FREQ=MONTHLY;UNTIL={today() - timedelta(days=400):%Y%m%d}",
                    "d": today() - timedelta(days=800),
                    "id": made["id"],
                },
            )
        assert client.get(f"/schedules/{made['id']}").json()["status"] == "active"
        client.post("/schedules/materialize")
        after = client.get(f"/schedules/{made['id']}").json()
        assert after["status"] == "ended"
        assert after["instances"] == []
        fc = client.get("/forecast", params={"account": CHECKING, "days": 30}).json()
        assert fc["coverage"]["schedules_active"] == 0

    def test_a_finished_schedule_is_ended_for_edits_and_resume(
        self, seeded: None, client: TestClient
    ) -> None:
        made = _create(client, once=True, dtstart=today().isoformat())
        (instance,) = _instances(client, made["id"])
        client.post(f"/transactions/{instance['transaction_id']}/void")
        assert client.patch(f"/schedules/{made['id']}", json={"amount": "-1.00"}).status_code == 422
        assert client.post(f"/schedules/{made['id']}/resume").status_code == 422


# ---------------------------------------------------------------------------
# MCP: an agent never writes UNTIL or COUNT=1 by hand
# ---------------------------------------------------------------------------


class TestMcp:
    def test_create_update_and_list_without_a_raw_rule(
        self,
        seeded_tokens: dict[str, str],  # noqa: F811
        live_server: LiveServer,  # noqa: F811
        client: TestClient,
    ) -> None:
        on = today() + timedelta(days=5)
        end = today() + timedelta(days=21)
        once, weekly = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "create_schedule",
                    {
                        "account": "assets.checking",
                        "payee": "Example Tuition",
                        "amount": "-900.00",
                        "category": "expenses.dining",
                        "once": True,
                        "dtstart": on.isoformat(),
                    },
                ),
                (
                    "create_schedule",
                    {
                        "account": "assets.checking",
                        "payee": "Example Gym",
                        "amount": "-30.00",
                        "category": "expenses.dining",
                        "rrule": "FREQ=WEEKLY",
                        "dtstart": today().isoformat(),
                        "ends_on": end.isoformat(),
                    },
                ),
            ],
        )
        assert once["status"] == weekly["status"] == "active"
        detail = client.get(f"/schedules/{once['id']}").json()
        assert (detail["once"], [i["date"] for i in detail["instances"]]) == (
            True,
            [on.isoformat()],
        )
        moved, listed = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "update_schedule",
                    {"schedule_id": weekly["id"], "ends_on": (end - timedelta(days=7)).isoformat()},
                ),
                ("list_schedules", {}),
            ],
        )
        assert moved["ends_on"] == (end - timedelta(days=7)).isoformat()
        assert moved["once"] is False
        rows = listed["result"] if isinstance(listed, dict) else listed
        by_id = {row["id"]: row for row in rows}
        assert by_id[once["id"]]["once"] is True and "ends_on" not in by_id[once["id"]]
        assert by_id[weekly["id"]]["ends_on"] == (end - timedelta(days=7)).isoformat()
        assert "once" not in by_id[weekly["id"]]
        (cleared,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [("update_schedule", {"schedule_id": weekly["id"], "ends_on": ""})],
        )
        assert cleared["ends_on"] is None and "UNTIL" not in cleared["rrule"]
