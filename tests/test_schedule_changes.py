"""An agent can explain a change to one payment and propose a rule edit (#1847)."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import Engine, select, text

import purser.db
from purser.models import AuditLog, Schedule
from tests.conftest import PinnedClock, today
from tests.test_matching import _imported
from tests.test_mcp import LiveServer, _mcp_call, live_server  # noqa: F401


def _schedule(client: TestClient, **fields: Any) -> dict[str, Any]:
    response = client.post(
        "/accounts", json={"name": "Example Cash", "type": "checking", "path": "assets.example"}
    )
    assert response.status_code == 201, response.text
    response = client.post(
        "/schedules",
        json={
            "account": "assets.example",
            "rrule": "FREQ=MONTHLY",
            "dtstart": (today() + timedelta(days=5)).isoformat(),
            "amount": "-43.00",
            "payee": "Example Supply",
            **fields,
        },
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


def _scheduled_transfer(client: TestClient, *, currency: str = "USD") -> dict[str, Any]:
    for side in ("source", "target"):
        made = client.post(
            "/accounts",
            json={"name": side, "type": "checking", "path": f"assets.{side}", "currency": currency},
        )
        assert made.status_code == 201, made.text
    created = client.post(
        "/schedules",
        json={
            "account": "assets.source",
            "counterparty_account": "assets.target",
            "memo": "Example transfer",
            "amount": "-30",
            "dtstart": (today() + timedelta(days=5)).isoformat(),
            "rrule": "FREQ=MONTHLY",
        },
    )
    assert created.status_code == 201, created.text
    return dict(created.json())


def test_one_schedule_read_has_history(admin_client: TestClient) -> None:
    schedule = _schedule(admin_client)
    assert "history" not in admin_client.get("/schedules").json()[0]
    detail = admin_client.get(f"/schedules/{schedule['id']}").json()
    assert detail["history"] == {
        "matched_count": 0,
        "gap_days": None,
        "from_planned_days": None,
        "planned_count": 0,
        "amount": None,
    }


@pytest.mark.parametrize("timing_varies", [True, False])
def test_agent_can_propose_varying_timing_and_the_person_can_apply_it(
    admin_client: TestClient,
    live_server: LiveServer,  # noqa: F811
    timing_varies: bool,
) -> None:
    schedule = _schedule(admin_client, timing_varies=not timing_varies)
    url = f"/schedules/{schedule['id']}"
    token = admin_client.post(
        "/tokens", json={"name": "my-agent", "scopes": ["read", "write"]}
    ).json()["token"]
    (proposal,) = _mcp_call(
        live_server.url,
        token,
        [
            (
                "update_schedule",
                {"schedule_id": schedule["id"], "propose": True, "timing_varies": timing_varies},
            ),
        ],
    )
    assert proposal["kind"] == "schedule_update"
    assert admin_client.get(url).json()["timing_varies"] is not timing_varies
    card = f"/suggestions/{proposal['suggestion_id']}"
    draft = admin_client.get(card).json()["draft"]
    assert draft["current"] == {"timing_varies": not timing_varies}
    assert draft["proposed"] == {"timing_varies": timing_varies}

    accepted = admin_client.post(f"{card}/decide", json={"decision": "accept"})

    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["schedule"]["timing_varies"] is timing_varies
    assert admin_client.get(url).json()["timing_varies"] is timing_varies


def test_varying_timing_keeps_the_payment_note_and_reports_actual_gaps(
    admin_client: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
) -> None:
    client = admin_client
    schedule = _schedule(client, timing_varies=True, rrule="FREQ=WEEKLY;INTERVAL=4")
    url = f"/schedules/{schedule['id']}"
    first, second, *_ = client.get(url).json()["instances"]
    note = "Order confirmation gives the new total."
    second_id = second["transaction_id"]
    edit = client.patch(f"/transactions/{second_id}", json={"amount": "-48", "note": note})
    assert edit.status_code == 200, edit.text

    for index, (txid, amount) in enumerate([(first["transaction_id"], "-43"), (second_id, "-48")]):
        paid_day = today() - timedelta(days=2)
        bank = _imported(
            client, migrated_engine, "assets.example", amount, paid_day, "Example Supply"
        )
        settled = client.post("/matching/match", json={"expected_id": txid, "posted_id": bank})
        assert settled.status_code == 200, settled.text
        if index == 0:
            detail = client.get(url).json()
            moved = next(row for row in detail["instances"] if row["transaction_id"] == second_id)
            assert moved["date"] == (paid_day + timedelta(weeks=4)).isoformat()
            assert moved["date"] != second["date"]
            assert moved["change_note"] == note
            pinned_clock.advance(timedelta(weeks=4))

    detail = client.get(url).json()
    assert detail["history"] == {
        "matched_count": 2,
        "gap_days": {"min": 28, "median": 28, "max": 28},
        "from_planned_days": None,
        "planned_count": None,
        "amount": {"min": "-48.0000", "max": "-43.0000", "currency": "USD"},
    }
    second_match = next(
        row for row in detail["matched_instances"] if row["transaction_id"] == second_id
    )
    assert second_match["change_note"] == note


def test_proposing_an_edit_with_the_current_display_name_keeps_the_matching_payee(
    admin_client: TestClient,
) -> None:
    schedule = _schedule(admin_client)
    url = f"/schedules/{schedule['id']}"
    with purser.db.get_sessionmaker()() as session:
        rule = session.get(Schedule, UUID(schedule["id"]))
        assert rule is not None and rule.payee_id is not None
        payee_id = rule.payee_id

    display_name = "Example Supplies"
    correction = admin_client.patch(
        f"/payees/{payee_id}/display-name",
        json={"expected": "Example Supply", "payee": display_name},
    )
    assert correction.status_code == 200, correction.text
    proposal = admin_client.patch(
        url, json={"propose": True, "payee": display_name, "amount": "-44"}
    )
    assert proposal.status_code == 200, proposal.text
    card = f"/suggestions/{proposal.json()['suggestion_id']}"
    draft = admin_client.get(card).json()["draft"]
    assert draft["current"] == {"amount": "-43.0000"}
    assert draft["proposed"] == {"amount": "-44.0000"}

    accepted = admin_client.post(f"{card}/decide", json={"decision": "accept"})
    assert accepted.status_code == 200, accepted.text
    assert admin_client.get(url).json()["payee"] == display_name
    with purser.db.get_sessionmaker()() as session:
        rule = session.get(Schedule, UUID(schedule["id"]))
        assert rule is not None and rule.payee_id == payee_id


def test_reschedule_keeps_latest_note_and_reset_clears_it(admin_client: TestClient) -> None:
    schedule = _schedule(admin_client)
    url = f"/schedules/{schedule['id']}"
    instance = admin_client.get(url).json()["instances"][0]
    txid = instance["transaction_id"]
    moved = (today() + timedelta(days=6)).isoformat()
    response = admin_client.post(
        f"/expected/{txid}/reschedule", json={"date": moved, "note": "Order confirmed"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["change_note"] == "Order confirmed"
    instance = admin_client.get(url).json()["instances"][0]
    assert instance["date"] == moved
    assert instance["change_note"] == "Order confirmed"
    assert instance["occurrence_date"] == schedule["dtstart"]

    edit = admin_client.patch(
        f"/transactions/{txid}", json={"amount": "-48", "note": "Price changed"}
    )
    assert edit.status_code == 200, edit.text
    assert admin_client.get(url).json()["instances"][0]["change_note"] == "Price changed"
    with purser.db.get_sessionmaker()() as session:
        audit = session.scalar(
            select(AuditLog)
            .where(
                AuditLog.action == "transaction.update",
                AuditLog.entity_id == UUID(txid),
            )
            .order_by(AuditLog.seq.desc())
            .limit(1)
        )
        assert audit is not None and audit.before_after is not None
        assert audit.before_after["before"]["change_note"] == "Order confirmed"
        assert audit.before_after["after"]["change_note"] == "Price changed"
    timeline = admin_client.get(f"/transactions/{txid}/history")
    assert timeline.status_code == 200, timeline.text
    assert any(
        "Order confirmed" in (change["detail"] or "") for change in timeline.json()["changes"]
    )
    assert admin_client.patch(f"/transactions/{txid}", json={"amount": "-49.00"}).status_code == 200
    assert admin_client.get(url).json()["instances"][0]["change_note"] is None
    assert (
        admin_client.patch(
            f"/transactions/{txid}", json={"amount": "-50.00", "note": "New estimate"}
        ).status_code
        == 200
    )
    reset = admin_client.post(f"/transactions/{txid}/reset-instance")
    assert reset.status_code == 200, reset.text
    assert admin_client.get(url).json()["instances"][0]["change_note"] is None


def test_entered_scheduled_transfer_edits_replace_and_clear_its_note(
    admin_client: TestClient,
) -> None:
    client = admin_client
    created = _scheduled_transfer(client)
    schedule = client.get(f"/schedules/{created['id']}").json()
    tx_id = schedule["instances"][0]["transaction_id"]
    tx_url = f"/transactions/{tx_id}"
    moved = client.post(
        f"/expected/{tx_id}/reschedule", json={"date": today().isoformat(), "note": "Paid early"}
    )
    assert moved.status_code == 200, moved.text
    entered = client.get(tx_url).json()
    assert entered["status"] == "pending"
    assert entered["change_note"] == "Paid early"

    edited = client.patch(
        tx_url, json={"account": "assets.source", "amount": "-35", "note": "Revised amount"}
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["change_note"] == "Revised amount"
    cleared = client.patch(tx_url, json={"account": "assets.source", "amount": "-40"})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["change_note"] is None


@pytest.mark.parametrize("operation", ["void_pending", "void_posted", "correct_posted"])
def test_payment_note_survives_transaction_lineage(
    admin_client: TestClient, operation: str
) -> None:
    client = admin_client
    schedule = _schedule(client)
    instance = client.get(f"/schedules/{schedule['id']}").json()["instances"][0]
    tx_id = instance["transaction_id"]
    tx_url = f"/transactions/{tx_id}"
    moved = client.post(
        f"/expected/{tx_id}/reschedule", json={"date": today().isoformat(), "note": "Paid early"}
    )
    assert moved.status_code == 200, moved.text
    if operation.endswith("posted"):
        posted = client.post(f"{tx_url}/post")
        assert posted.status_code == 200, posted.text
    if operation.startswith("void"):
        voided = client.post(f"{tx_url}/void", json={})
        assert voided.status_code == 200, voided.text
        restored = client.post(f"{tx_url}/restore")
        assert restored.status_code == 200, restored.text
    else:
        corrected = client.patch(tx_url, json={"amount": "-44"})
        assert corrected.status_code == 200, corrected.text
    assert client.get(tx_url).json()["change_note"] == "Paid early"


def test_note_only_edits_store_and_audit_the_note(admin_client: TestClient) -> None:
    client = admin_client
    schedule = _schedule(client)
    instance = client.get(f"/schedules/{schedule['id']}").json()["instances"][0]
    tx_id = instance["transaction_id"]
    tx_url = f"/transactions/{tx_id}"
    same_day = {"date": instance["date"]}
    dated = client.post(
        f"/expected/{tx_id}/reschedule", json={**same_day, "note": "Confirmed date"}
    )
    assert dated.status_code == 200, dated.text
    assert dated.json()["change_note"] == "Confirmed date"
    noted = client.patch(tx_url, json={"note": "Confirmed delivery"})
    assert noted.status_code == 200, noted.text
    assert noted.json()["change_note"] == "Confirmed delivery"
    assert client.post(f"/expected/{tx_id}/reschedule", json=same_day).status_code == 200
    assert client.patch(tx_url, json={}).status_code == 200
    assert client.get(tx_url).json()["change_note"] == "Confirmed delivery"
    with purser.db.get_sessionmaker()() as session:
        edits = session.scalars(
            select(AuditLog)
            .where(AuditLog.entity_id == UUID(tx_id), AuditLog.action == "transaction.update")
            .order_by(AuditLog.seq)
        ).all()
        pairs = [
            (
                entry.before_after["before"]["change_note"],
                entry.before_after["after"]["change_note"],
            )
            for entry in edits
            if entry.before_after and "change_note" in entry.before_after["after"]
        ]
        assert pairs == [(None, "Confirmed date"), ("Confirmed date", "Confirmed delivery")]


def test_proposal_withholds_a_payee_that_has_no_row(
    admin_client: TestClient,
    live_server: LiveServer,  # noqa: F811
) -> None:
    client = admin_client
    schedule = _schedule(client)
    proposal = client.patch(
        f"/schedules/{schedule['id']}",
        json={"propose": True, "payee": "Quokka Clinic", "note": "Quokka Clinic moved"},
    )
    assert proposal.status_code == 200, proposal.text
    card = f"/suggestions/{proposal.json()['suggestion_id']}"
    assert client.get(card).json()["draft"]["proposed"]["payee"] == "Quokka Clinic"
    token = client.post("/tokens", json={"name": "Review", "scopes": ["read"]}).json()["token"]
    (tools,) = _mcp_call(
        live_server.url,
        token,
        [("list_suggestions", {"kind": "schedule_update", "withhold": ["payee"]})],
    )
    for result in (
        tools,
        client.get(card, params={"withhold": "payee"}).json(),
        client.get("/suggestions", params={"kind": "schedule_update", "withhold": "payee"}).json(),
    ):
        assert "Quokka" not in str(result)
    rejected = client.post(f"{card}/decide", json={"decision": "reject"})
    assert rejected.status_code == 200, rejected.text
    assert "Quokka" not in client.get(card, params={"withhold": "payee"}).text


def test_proposal_headline_uses_the_live_schedule_name(admin_client: TestClient) -> None:
    client = admin_client
    schedule = _schedule(client)
    url = f"/schedules/{schedule['id']}"
    assert client.patch(url, json={"memo": "Earlier label"}).status_code == 200
    response = client.patch(url, json={"propose": True, "match_days": 5})
    assert response.status_code == 200, response.text
    card = f"/suggestions/{response.json()['suggestion_id']}"
    assert client.patch(url, json={"memo": "Current label"}).status_code == 200
    content = client.get(card).json()
    assert content["status"] == "open"
    assert content["headline"] == "Proposed schedule change for Current label"
    assert "Current label" not in client.get(card, params={"withhold": "description"}).text


def test_proposal_carries_the_schedule_currency(admin_client: TestClient) -> None:
    client = admin_client
    created = _scheduled_transfer(client, currency="EUR")
    response = client.patch(f"/schedules/{created['id']}", json={"propose": True, "amount": "-48"})
    assert response.status_code == 200, response.text
    card = client.get(f"/suggestions/{response.json()['suggestion_id']}").json()
    assert card["draft"]["currency"] == "EUR"


def test_schedule_proposal_is_optional_and_accept_edits_existing_rule(
    admin_client: TestClient,
) -> None:
    schedule = _schedule(admin_client)
    url = f"/schedules/{schedule['id']}"
    before = admin_client.get("/attention/summary").json()["counted"]
    proposed = admin_client.patch(
        url, json={"propose": True, "match_days": 5, "note": "Payments land later"}
    )
    assert proposed.status_code == 200, proposed.text
    assert admin_client.get(url).json()["match_days"] == 3
    card = f"/suggestions/{proposed.json()['suggestion_id']}"
    draft = admin_client.get(card).json()
    assert draft["kind"] == "schedule_update"
    assert draft["draft"]["current"] == {"match_days": 3}
    assert draft["draft"]["proposed"] == {"match_days": 5}
    assert draft["evidence_summary"]["note"] == "Payments land later"

    summary = admin_client.get("/attention/summary").json()
    types = {row["key"]: row for row in summary["types"]}
    assert summary["counted"] == before
    assert types["schedule_changes"]["count"] == 1
    assert types["recommended_schedules"]["count"] == 0
    dismissed = admin_client.post(
        "/attention/dismiss",
        json={"kind": "recommended_schedules", "decision": "reject", "confirm_count": 0},
    )
    assert dismissed.status_code == 200, dismissed.text
    assert admin_client.get(card).json()["status"] == "open"

    decision = admin_client.post(f"{card}/decide", json={"decision": "accept"})
    assert decision.status_code == 200, decision.text
    assert decision.json()["schedule"]["id"] == schedule["id"]
    assert admin_client.get(url).json()["match_days"] == 5


def test_replacing_and_changing_schedule_withdraw_the_old_proposal(
    admin_client: TestClient,
) -> None:
    schedule = _schedule(admin_client)
    url = f"/schedules/{schedule['id']}"

    def propose(days: int) -> str:
        response = admin_client.patch(url, json={"propose": True, "match_days": days})
        assert response.status_code == 200, response.text
        return f"/suggestions/{response.json()['suggestion_id']}"

    first = propose(5)
    second = propose(4)
    assert first != second
    assert admin_client.get(first).json()["status"] == "withdrawn"
    assert admin_client.post(f"{first}/decide", json={"decision": "accept"}).status_code == 422

    assert admin_client.patch(url, json={"memo": "Example renewal"}).status_code == 200
    assert admin_client.get(second).json()["status"] == "open"
    assert admin_client.patch(url, json={"match_days": 1}).status_code == 200
    assert admin_client.get(second).json()["status"] == "withdrawn"
    assert admin_client.post(f"{second}/decide", json={"decision": "accept"}).status_code == 422
    assert admin_client.get(url).json()["match_days"] == 1


def test_history_reads_existing_links_and_undo_restores_note(
    admin_client: TestClient, migrated_engine: Engine
) -> None:
    schedule = _schedule(admin_client)
    url = f"/schedules/{schedule['id']}"
    first, second, *_ = admin_client.get(url).json()["instances"]
    txid = first["transaction_id"]
    moved = (today() + timedelta(days=6)).isoformat()
    response = admin_client.post(
        f"/expected/{txid}/reschedule", json={"date": moved, "note": "Order confirmed"}
    )
    assert response.status_code == 200, response.text

    # Both of these bank rows predate schedule creation. Only the linked
    # one counts, and the latest planned day never replaces the original slot.
    early = today() - timedelta(days=2)
    posted = _imported(
        admin_client, migrated_engine, "assets.example", "-44", early, "Example Supply"
    )
    _imported(admin_client, migrated_engine, "assets.example", "-99", early, "Example Supply")
    first_match = admin_client.post(
        "/matching/match", json={"expected_id": txid, "posted_id": posted}
    )
    assert first_match.status_code == 200, first_match.text
    another = _imported(
        admin_client,
        migrated_engine,
        "assets.example",
        "-49",
        today() - timedelta(days=1),
        "Example Supply",
    )
    response = admin_client.post(
        "/matching/match", json={"expected_id": second["transaction_id"], "posted_id": another}
    )
    assert response.status_code == 200, response.text
    detail = admin_client.get(url).json()
    assert detail["history"]["matched_count"] == 2
    assert detail["history"]["planned_count"] == 2
    assert detail["history"]["gap_days"] == {"min": 1, "median": 1, "max": 1}
    assert detail["history"]["amount"] == {"min": "-49.0000", "max": "-44.0000", "currency": "USD"}
    assert detail["history"]["from_planned_days"]["max"] == -7
    assert any(row["change_note"] == "Order confirmed" for row in detail["matched_instances"])

    undone = admin_client.post(f"/matching/{first_match.json()['id']}/unmatch")
    assert undone.status_code == 200, undone.text
    after = admin_client.get(url).json()
    assert after["history"]["matched_count"] == 1
    assert after["history"]["gap_days"] is None
    restored = next(row for row in after["instances"] if row["transaction_id"] == txid)
    assert restored["date"] == moved
    assert restored["change_note"] == "Order confirmed"


def test_proposed_lines_are_validated_and_each_changed_value_is_shown(
    admin_client: TestClient,
) -> None:
    schedule = _schedule(admin_client)
    url = f"/schedules/{schedule['id']}"
    for name in ("Materials", "Fees"):
        result = admin_client.post(
            "/categories",
            json={"type": "category_expense", "name": name, "path": f"expenses.{name.lower()}"},
        )
        assert result.status_code == 201, result.text
    proposed = admin_client.patch(
        url,
        json={
            "propose": True,
            "lines": [
                {"category": "expenses.materials", "amount": "-30.00"},
                {"category": "expenses.fees", "amount": "-20.00", "memo": "Example fee"},
            ],
        },
    )
    assert proposed.status_code == 200, proposed.text
    card = f"/suggestions/{proposed.json()['suggestion_id']}"
    draft = admin_client.get(card).json()["draft"]
    assert draft["current"] == {"amount": "-43.0000", "lines": [], "on_difference": "line"}
    # A schedule's first lines leave a difference uncategorized, and the card says so.
    assert draft["proposed"]["on_difference"] == "uncategorized"
    assert draft["proposed"]["amount"] == "-50.0000"
    assert draft["proposed"]["lines"][1]["memo"] == "Example fee"
    assert admin_client.get(url).json()["lines"] == []
    accepted = admin_client.post(f"{card}/decide", json={"decision": "accept"})
    assert accepted.status_code == 200, accepted.text
    assert admin_client.get(url).json()["amount"] == "-50.0000"
    assert admin_client.get(url).json()["on_difference"] == "uncategorized"
    assert admin_client.get(url).json()["lines"][1]["memo"] == "Example fee"


def test_proposal_rejection_memory_snooze_ending_and_no_op(admin_client: TestClient) -> None:
    schedule = _schedule(admin_client)
    url = f"/schedules/{schedule['id']}"
    empty = admin_client.patch(url, json={"propose": True, "match_days": 3})
    assert empty.status_code == 422
    assert "does not change the schedule" in empty.json()["detail"]
    offer = {"propose": True, "match_days": 4}
    first = admin_client.patch(url, json=offer)
    assert first.status_code == 200, first.text
    path = f"/suggestions/{first.json()['suggestion_id']}"
    rejected = admin_client.post(f"{path}/decide", json={"decision": "reject"})
    assert rejected.json()["suggestion"]["reject_scope"] == "exact"
    assert admin_client.patch(url, json={**offer, "note": "Another note"}).status_code == 422
    second = admin_client.patch(url, json={**offer, "match_days": 5})
    assert second.status_code == 200, second.text
    path = f"/suggestions/{second.json()['suggestion_id']}"
    snoozed = admin_client.post(f"{path}/decide", json={"decision": "snooze"})
    assert (
        snoozed.json()["suggestion"]["snooze_until"] == (today() + timedelta(days=30)).isoformat()
    )
    assert admin_client.get("/suggestions?kind=schedule_update").json() == []
    third = admin_client.patch(url, json={**offer, "match_days": 2})
    assert third.status_code == 200, third.text
    assert admin_client.get(path).json()["status"] == "withdrawn"
    new_path = f"/suggestions/{third.json()['suggestion_id']}"
    assert admin_client.post(f"{url}/end").status_code == 200
    assert admin_client.get(new_path).json()["status"] == "withdrawn"


def test_mcp_history_proposal_and_note_share_the_rest_rules(
    admin_client: TestClient,
    live_server: LiveServer,  # noqa: F811
    migrated_engine: Engine,
) -> None:
    schedule = _schedule(admin_client)
    url = f"/schedules/{schedule['id']}"
    txid = admin_client.get(url).json()["instances"][0]["transaction_id"]
    token = admin_client.post(
        "/tokens", json={"name": "my-agent", "scopes": ["read", "write"]}
    ).json()["token"]
    history, changed, limited, proposal = _mcp_call(
        live_server.url,
        token,
        [
            ("get_schedule_history", {"schedule_id": schedule["id"]}),
            ("override_instance", {"transaction_id": txid, "amount": "-48.00", "note": "x" * 200}),
            ("override_instance", {"transaction_id": txid, "amount": "-49.00", "note": "x" * 201}),
            (
                "update_schedule",
                {"schedule_id": schedule["id"], "amount": "-45.00005", "propose": True},
            ),
        ],
    )
    assert history["history"] == admin_client.get(url).json()["history"]
    assert changed["change_note"] == "x" * 200
    assert "error" in limited
    assert proposal["kind"] == "schedule_update"
    shown = admin_client.get(f"/suggestions/{proposal['suggestion_id']}").json()["draft"]
    assert shown["proposed"]["amount"] == "-45.0001"
    assert admin_client.get(url).json()["amount"] == "-43.0000"
    with migrated_engine.connect() as conn:
        encrypted = conn.execute(
            text("SELECT change_note_enc FROM transactions WHERE stable_id = :id"),
            {"id": txid},
        ).scalar_one()
        assert b"x" * 200 not in encrypted
    grouped, hidden, dismissed, decided = _mcp_call(
        live_server.url,
        token,
        [
            ("needs_attention", {"kind": "schedule_changes"}),
            ("list_suggestions", {"kind": "schedule_update", "withhold": ["amount"]}),
            (
                "dismiss_recommendation",
                {"kind": "schedule_changes", "decision": "reject", "confirm_count": 1},
            ),
            (
                "decide_suggestion",
                {"suggestion_id": proposal["suggestion_id"], "decision": "accept"},
            ),
        ],
    )
    (group,) = grouped["groups"]
    (item,) = group["items"]
    assert group["counted"] == 0
    assert [action["label"] for action in item["actions"]] == [
        "Apply changes",
        "Snooze 30d",
        "Reject",
    ]
    assert hidden["items"][0]["draft"]["current"] == {}
    assert hidden["items"][0]["draft"]["proposed"] == {}
    assert "error" in dismissed
    assert decided["status"] == "accepted"
    assert admin_client.get(url).json()["amount"] == "-45.0001"


def test_schedule_proposal_and_direct_update_serialize(admin_client: TestClient) -> None:
    schedule = _schedule(admin_client)
    url = f"/schedules/{schedule['id']}"
    filing = Barrier(2)

    def propose(days: int) -> Response:
        filing.wait(timeout=10)
        return admin_client.patch(url, json={"propose": True, "match_days": days})

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(propose, 4), pool.submit(propose, 5)
        results = [first.result(timeout=20), second.result(timeout=20)]
    assert all(r.status_code == 200 for r in results), [r.text for r in results]
    cards = [r.json()["suggestion_id"] for r in results]
    (current,) = admin_client.get("/suggestions?kind=schedule_update").json()
    earlier = next(card for card in cards if card != current["id"])
    assert admin_client.get(f"/suggestions/{earlier}").json()["status"] == "withdrawn"

    deciding = Barrier(2)

    def decide() -> Response:
        deciding.wait(timeout=10)
        return admin_client.post(
            f"/suggestions/{current['id']}/decide", json={"decision": "accept"}
        )

    def edit() -> Response:
        deciding.wait(timeout=10)
        return admin_client.patch(url, json={"match_days": 1})

    with ThreadPoolExecutor(max_workers=2) as pool:
        decision, update = pool.submit(decide), pool.submit(edit)
        accepted, updated = decision.result(timeout=20), update.result(timeout=20)
    assert accepted.status_code in (200, 422), accepted.text
    assert updated.status_code == 200, updated.text
    assert admin_client.get(url).json()["match_days"] == 1
    assert admin_client.get("/suggestions?kind=schedule_update").json() == []
