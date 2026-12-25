"""Queue, thread, claim and privacy behavior against synthetic Postgres data."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from purser import audit, crypto, event_catalog
from purser.agent_ui import requests, settings
from purser.models import AgentRequest, AgentRequestClaim, ApiToken, AuditLog, Event
from tests import bank_text
from tests.conftest import now, today
from tests.people import add_person
from tests.test_mcp import live_server  # noqa: F401 (fixture)

QUEUE = "/agent-requests"
PAGE = {"kind": "page", "route": "/", "title": "Overview"}
PERSON_WORDS = "Check the balance. I saw py_8k2mq4x7ra."


def create_request(
    client: TestClient,
    *,
    mode: str = "question",
    text: str = PERSON_WORDS,
    anchors: list | None = None,
) -> dict:
    response = client.post(QUEUE, json={"mode": mode, "text": text, "anchors": anchors or [PAGE]})
    assert response.status_code == 201, response.text
    return response.json()


def token(client: TestClient, *scopes: str) -> tuple[dict[str, str], UUID]:
    response = client.post("/tokens", json={"name": "Example agent", "scopes": list(scopes)})
    assert response.status_code == 201, response.text
    payload = response.json()
    return {"Authorization": f"Bearer {payload['token']}"}, UUID(payload["id"])


def claim(client: TestClient, request_id: str, headers: dict[str, str]) -> dict:
    response = client.post(f"{QUEUE}/{request_id}/claim", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_session_and_token_scopes(admin_client: TestClient) -> None:
    reader, _ = token(admin_client, "read")
    writer, _ = token(admin_client, "write")
    assert (
        admin_client.post(
            QUEUE,
            headers=reader,
            json={"mode": "question", "text": "Hello", "anchors": [PAGE]},
        ).status_code
        == 403
    )
    first = create_request(admin_client, mode="change")
    second = create_request(admin_client)
    path = f"{QUEUE}/{first['id']}"
    assert admin_client.post(f"{path}/claim").status_code == 403
    assert admin_client.post(f"{path}/claim", headers=writer).status_code == 403
    assert (
        admin_client.post(
            f"{path}/reply",
            headers={"Origin": "https://example.com"},
            json={"text": "Cross-site"},
        ).status_code
        == 403
    )
    held = claim(admin_client, first["id"], reader)
    assert held["claim_id"] and held["prompt"]
    assert held["entries"][0]["text"] == PERSON_WORDS
    assert claim(admin_client, second["id"], reader)["claim_id"] != held["claim_id"]
    assert (
        admin_client.post(
            f"{path}/answer",
            headers=reader,
            json={
                "claim_id": held["claim_id"],
                "text": "Read access is sufficient to answer.",
            },
        ).status_code
        == 422
    )
    answer = admin_client.post(
        f"{path}/answer",
        headers=reader,
        json={
            "claim_id": held["claim_id"],
            "text": "I could not edit the ledger.",
            "outcome": "could_not",
            "changes": [],
        },
    )
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "answered"


def test_two_tokens_race_for_one_claim(admin_client: TestClient) -> None:
    a, _ = token(admin_client, "read")
    b, _ = token(admin_client, "read")
    request_id = create_request(admin_client)["id"]

    def try_claim(headers: dict[str, str]) -> int:
        return admin_client.post(f"{QUEUE}/{request_id}/claim", headers=headers).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(try_claim, (a, b))) == [200, 409]


def test_answer_requeues_pending_reply_and_resend_copies_it(admin_client: TestClient) -> None:
    reader, _ = token(admin_client, "read")
    request = create_request(admin_client, text="First question")
    path = f"{QUEUE}/{request['id']}"
    held = claim(admin_client, request["id"], reader)
    reply = admin_client.post(
        f"{path}/reply",
        json={
            "text": "Actually, change this instead.",
            "mode": "change",
        },
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["status"] == "claimed"
    assert reply.json()["prompt"] == held["prompt"]
    assert reply.json()["entries"][-1]["mode"] == "change"
    answer = admin_client.post(
        f"{path}/answer",
        headers=reader,
        json={
            "claim_id": held["claim_id"],
            "text": "Here is the answer to the first question.",
        },
    )
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "queued"
    queued = admin_client.get(path).json()
    assert queued["mode"] == "change" and "Mode: CHANGE" in queued["prompt"]
    assert queued["entries"][-1]["kind"] == "answer"
    assert queued["entries"][-1]["mode"] == "question"
    assert admin_client.post(f"{QUEUE}/clear").json() == {"cleared": 1}
    resent = admin_client.post(f"{path}/resend")
    assert resent.status_code == 201, resent.text
    resent = resent.json()
    assert resent["mode"] == "change"
    assert resent["id"] != request["id"]
    assert resent["anchors"] == request["anchors"]
    assert [entry["text"] for entry in resent["entries"]] == ["Actually, change this instead."]
    assert admin_client.get(path).json()["status"] == "cleared"


def test_seen_matches_the_answer_and_reopening_resets_the_badge(admin_client: TestClient) -> None:
    reader, _ = token(admin_client, "read")
    request_id = create_request(admin_client)["id"]
    path = f"{QUEUE}/{request_id}"
    previous_answer = None
    for subject in ("first", "second"):
        held = claim(admin_client, request_id, reader)
        posted = admin_client.post(
            f"{path}/answer",
            headers=reader,
            json={
                "claim_id": held["claim_id"],
                "text": subject,
            },
        )
        assert posted.status_code == 200, posted.text
        assert admin_client.get(f"{QUEUE}/summary").json()["answered_unseen"] == 1
        answer_id = admin_client.get(path).json()["entries"][-1]["id"]
        if previous_answer is not None:
            stale = admin_client.post(f"{path}/seen", json={"answer_id": previous_answer})
            assert stale.status_code == 200 and stale.json()["seen_at"] is None
            assert admin_client.get(f"{QUEUE}/summary").json()["answered_unseen"] == 1
        seen = admin_client.post(f"{path}/seen", json={"answer_id": answer_id})
        assert seen.status_code == 200 and seen.json()["seen_at"] is not None
        assert admin_client.get(f"{QUEUE}/summary").json()["answered_unseen"] == 0
        previous_answer = answer_id
        reply = admin_client.post(f"{path}/reply", json={"text": "More, please."})
        assert reply.status_code == 200 and reply.json()["seen_at"] is None


def test_lapse_uses_deadline_and_renewal_belongs_to_latest_window(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    reader, _ = token(admin_client, "read")
    request_id = create_request(admin_client)["id"]
    path = f"{QUEUE}/{request_id}"
    held = claim(admin_client, request_id, reader)
    activity = admin_client.post(
        f"{path}/activity",
        headers=reader,
        json={
            "claim_id": held["claim_id"],
            "text": "Read the request.",
        },
    )
    assert activity.status_code == 200, activity.text
    assert activity.json()["lease_until"] > held["lease_until"]
    request_uuid = UUID(request_id)
    deadline = now() - timedelta(minutes=1)
    db_session.execute(
        update(AgentRequest)
        .where(AgentRequest.id == request_uuid)
        .values(
            lease_until=deadline,
        )
    )
    db_session.commit()
    requests.sweep(db_session)
    db_session.commit()
    first = db_session.get(AgentRequestClaim, UUID(held["claim_id"]))
    assert first is not None and first.ended_at == deadline and first.ended_by == "lapse"
    queued = admin_client.get(path).json()
    assert queued["entries"][-1]["text"] == "Released: the agent stopped responding"
    held_again = claim(admin_client, request_id, reader)
    assert held_again["claim_id"] != held["claim_id"]
    assert (
        admin_client.post(
            f"{path}/release",
            headers=reader,
            json={
                "claim_id": held["claim_id"],
            },
        ).status_code
        == 409
    )
    assert (
        admin_client.post(
            f"{path}/release",
            headers=reader,
            json={
                "claim_id": held_again["claim_id"],
                "reason": "Pause for now.",
            },
        ).status_code
        == 200
    )
    db_session.execute(
        update(AgentRequest)
        .where(AgentRequest.id == request_uuid)
        .values(
            queued_at=now() - timedelta(days=8),
        )
    )
    db_session.commit()
    requests.sweep(db_session)
    db_session.commit()
    assert admin_client.get(path).json()["status"] == "expired"


def _account(client: TestClient, name: str, type_: str, category: bool = False) -> dict:
    response = client.post(
        "/categories" if category else "/accounts", json={"name": name, "type": type_}
    )
    assert response.status_code == 201, response.text
    return response.json()


def _transaction(client: TestClient, *, account: str, category: str) -> dict:
    response = bank_text.post(
        client,
        "/transactions",
        json={
            "account": account,
            "category": category,
            "date": today().isoformat(),
            "amount": "-742.67",
            "payee": "Example Studio",
            "description": "Consulting materials",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_panel_list_projects_pin_anchors_and_seen_for_sessions_only(
    admin_client: TestClient, db_session: Session
) -> None:
    cash = _account(admin_client, "Example checking", "checking")
    category = _account(admin_client, "Materials", "category_expense", category=True)
    tx = _transaction(admin_client, account=cash["path"], category=category["path"])
    anchor = {"kind": "transaction", "transaction_id": tx["id"]}
    person_text = "What was the 742.67 charge?"
    reader, _ = token(admin_client, "read")
    active = create_request(admin_client, anchors=[anchor], text=person_text)
    recent = create_request(admin_client, anchors=[anchor, PAGE])
    old = create_request(admin_client, anchors=[anchor])
    create_request(admin_client)
    for item in (recent, old):
        held = claim(admin_client, item["id"], reader)
        path = f"{QUEUE}/{item['id']}"
        response = admin_client.post(
            f"{path}/answer",
            headers=reader,
            json={"claim_id": held["claim_id"], "text": "Reviewed the transaction."},
        )
        assert response.is_success, response.text
        answered = admin_client.get(path).json()
        if item == recent:
            seen = admin_client.post(
                f"{path}/seen", json={"answer_id": answered["entries"][-1]["id"]}
            )
            assert seen.is_success, seen.text

    week_ago = requests._instant(db_session) - timedelta(days=8)
    db_session.execute(
        update(AgentRequest)
        .where(AgentRequest.id.in_([UUID(active["id"]), UUID(recent["id"])]))
        .values(created_at=week_ago)
    )
    db_session.execute(
        update(AgentRequest).where(AgentRequest.id == UUID(old["id"])).values(answered_at=week_ago)
    )
    db_session.commit()

    session_list = admin_client.get(QUEUE)
    assert session_list.is_success, session_list.text
    listing = {item["id"]: item for item in session_list.json()}
    assert listing[active["id"]]["transaction_ids"] == [tx["id"]]
    assert listing[active["id"]]["seen_at"] is None
    assert listing[recent["id"]]["seen_at"] and listing[recent["id"]]["answered_at"]

    (first,) = admin_client.get(QUEUE, params={"for_pins": True, "limit": 1}).json()
    (second,) = admin_client.get(
        QUEUE,
        params={"for_pins": True, "before": first["created_at"], "before_id": first["id"]},
    ).json()
    assert {first["id"], second["id"]} == {active["id"], recent["id"]}

    token_list = admin_client.get(
        QUEUE, headers=reader, params={"for_pins": True, "withhold": "amount"}
    )
    assert token_list.is_success, token_list.text
    assert "742.67" not in token_list.text
    token_items = {item["id"]: item for item in token_list.json()}
    assert active["id"] in token_items
    assert set(token_items[active["id"]]).isdisjoint({"transaction_ids", "seen_at", "answered_at"})

    (first_open,) = admin_client.get(QUEUE, params={"limit": 1}).json()
    after_open = admin_client.get(
        QUEUE,
        params={
            "before": first_open["created_at"],
            "before_id": first_open["id"],
            "before_open": True,
        },
    ).json()
    assert after_open[0]["id"] == active["id"]
    assert recent["id"] in {item["id"] for item in after_open}


def test_session_record_counts_follow_the_answered_claim(admin_client: TestClient) -> None:
    cash = _account(admin_client, "Example cash", "checking")
    initial = _account(admin_client, "Materials", "category_expense", category=True)
    updated = _account(admin_client, "Equipment", "category_expense", category=True)
    transaction = _transaction(admin_client, account=cash["path"], category=initial["path"])
    agent, _ = token(admin_client, "read", "write")
    request = create_request(admin_client, mode="change")
    path = f"{QUEUE}/{request['id']}"

    held = claim(admin_client, request["id"], agent)
    patch = admin_client.patch(
        f"/transactions/{transaction['id']}",
        headers=agent,
        json={"category": updated["path"]},
    )
    assert patch.is_success, patch.text
    pending = admin_client.get(f"{path}/changes").json()
    first_count = len(pending["record"])
    assert first_count and pending["active_record_count"] == first_count
    first = admin_client.post(
        f"{path}/answer",
        headers=agent,
        json={"claim_id": held["claim_id"], "text": "Categorized.", "changes": []},
    )
    assert first.is_success, first.text
    first_id = admin_client.get(path).json()["entries"][-1]["id"]

    assert admin_client.post(
        f"{path}/reply", json={"text": "What changed?", "mode": "question"}
    ).is_success
    held = claim(admin_client, request["id"], agent)
    follow_up = admin_client.post(
        f"{path}/answer",
        headers=agent,
        json={"claim_id": held["claim_id"], "text": "I checked the category."},
    )
    assert follow_up.is_success, follow_up.text
    second_id = admin_client.get(path).json()["entries"][-1]["id"]
    changes = admin_client.get(f"{path}/changes").json()
    assert changes["answer_record_counts"] == {first_id: first_count, second_id: 0}
    assert len(changes["record"]) == first_count
    token_record = admin_client.get(f"{path}/changes", headers=agent).json()
    assert set(token_record) == {"reported", "record", "unreported", "overlap"}


def test_change_record_only_covers_claims_and_projects_visible_fields(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    agent, token_id = token(admin_client, "read", "write")
    reader, _ = token(admin_client, "read")
    cash = _account(admin_client, "Example cash", "checking")
    old = _account(admin_client, "Supplies", "category_expense", category=True)
    new = _account(admin_client, "Materials", "category_expense", category=True)
    tx = _transaction(admin_client, account=cash["path"], category=old["path"])
    request_id = create_request(
        admin_client,
        mode="change",
        anchors=[
            {"kind": "transaction", "transaction_id": tx["id"], "account_id": cash["id"]},
        ],
    )["id"]
    path = f"{QUEUE}/{request_id}"
    audit.record(
        db_session,
        actor_token_id=token_id,
        action="account.update",
        entity_type="account",
        entity_id=UUID(cash["id"]),
        after={"name": "Outside the window"},
    )
    db_session.commit()
    held = claim(admin_client, request_id, agent)
    other = claim(admin_client, create_request(admin_client)["id"], agent)
    changed = admin_client.patch(
        f"/transactions/{tx['id']}",
        headers=agent,
        json={
            "category": new["path"],
        },
    )
    assert changed.status_code == 200, changed.text
    audit.record(
        db_session,
        actor_token_id=token_id,
        action="account.map",
        entity_type="account",
        entity_id=UUID(cash["id"]),
        after={"external_id": "PRIVATE_PROVIDER_ID"},
    )
    audit.record(
        db_session,
        actor_token_id=token_id,
        action="user.create",
        entity_type="user",
        entity_id=uuid4(),
        after={"email": "admin-only@example.com"},
    )
    db_session.commit()
    missing = str(uuid4())
    posted = admin_client.post(
        f"{path}/answer",
        headers=agent,
        json={
            "claim_id": held["claim_id"],
            "text": "Updated this transaction.",
            "changes": [
                {"kind": "transaction", "id": tx["id"], "note": "Moved to materials."},
                {"kind": "rule", "id": missing, "note": "Removed."},
            ],
            "refs": [{"kind": "transaction", "id": tx["id"]}, {"kind": "rule", "id": missing}],
        },
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["dropped_refs"] == [{"kind": "rule", "id": missing}]
    response = admin_client.get(f"{path}/changes", headers=reader)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["overlap"] is True
    assert data["reported"][-1]["not_found"] is True
    assert data["reported"][0]["label"] == "Example Studio"
    assert data["unreported"] == [{"kind": "account", "id": cash["id"]}]
    assert any(
        item["undo"]
        == {
            "tool": "update_transaction",
            "arguments": {
                "transaction_id": tx["id"],
                "category": old["path"],
            },
        }
        for item in data["record"]
    ), data["record"]
    for private in ("PRIVATE_PROVIDER_ID", "admin-only@example.com", "Outside the window"):
        assert private not in response.text
    assert admin_client.get(f"{path}/changes?withhold=amount", headers=reader).status_code == 200
    assert (
        admin_client.post(
            f"{QUEUE}/{other['id']}/release",
            headers=agent,
            json={
                "claim_id": other["claim_id"],
            },
        ).status_code
        == 200
    )


def test_presence_and_prompt_withhold(admin_client: TestClient) -> None:
    cash = _account(admin_client, "Example cash", "checking")
    category = _account(admin_client, "Supplies", "category_expense", category=True)
    tx = _transaction(admin_client, account=cash["path"], category=category["path"])
    reader, _ = token(admin_client, "read")
    request_id = create_request(
        admin_client,
        text="What was the 742.67 charge?",
        anchors=[
            {"kind": "transaction", "transaction_id": tx["id"], "account_id": cash["id"]},
        ],
    )["id"]
    assert admin_client.get(f"{QUEUE}/summary").json()["agent"]["state"] == "never"
    response = admin_client.post(f"{QUEUE}/{request_id}/claim?withhold=amount", headers=reader)
    assert response.status_code == 200, response.text
    assert "742.67" not in response.text
    visible = admin_client.get(f"{QUEUE}/{request_id}").json()
    assert '"amount": "-742.67"' in visible["prompt"]
    assert "-742.67" in visible["anchors"][0]["label"]
    assert "-742.6700" not in visible["anchors"][0]["label"]
    presence = admin_client.get(f"{QUEUE}/summary").json()["agent"]
    assert presence["state"] == "connected" and presence["token_name"] == "Example agent"


@pytest.mark.parametrize("withhold", ["amount", "description"])
def test_saved_search_withhold_in_claim_and_thread(
    admin_client: TestClient,
    withhold: str,
) -> None:
    query = (
        'desc:"Example private memo" memo:"Check amount:" amount:"739561" '
        'amount:42.10 amount:>100 amount:"10..20" status:posted'
    )
    filters = {"q": query, "status": "posted", "min_amount": "385.75"}
    page = {"route": "/transactions", "filters": filters}
    created = admin_client.post(
        QUEUE,
        json={
            "mode": "question",
            "text": "Explain these transactions.",
            "anchors": [{"kind": "page", "title": "Transactions", **page}],
            "view": page,
        },
    )
    assert created.status_code == 201, created.text
    path = f"{QUEUE}/{created.json()['id']}"
    reader, _ = token(admin_client, "read")

    claimed = admin_client.post(f"{path}/claim", headers=reader, params={"withhold": withhold})
    thread = admin_client.get(path, headers=reader, params={"withhold": withhold})
    for response in (claimed, thread):
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["view"]["route"] == "/transactions"
        if withhold == "amount":
            for private in ("42.10", "amount:>100", "10..20", "385.75", "739561"):
                assert private not in response.text
            for visible in (result["view"], result["anchors"][0]):
                assert visible["filters"]["status"] == "posted"
                assert "Example private memo" in visible["filters"]["q"]
                assert 'memo:"Check amount:"' in visible["filters"]["q"]
                assert "status:posted" in visible["filters"]["q"]
                assert "min_amount" not in visible["filters"]
            assert "Example private memo" in result["prompt"]
        else:
            assert "Example private memo" not in response.text
            assert result["view"]["filters"] is None and result["anchors"][0]["filters"] is None
        assert withhold in result["withheld"]

    original = admin_client.get(path, headers=reader).json()
    assert original["view"]["filters"] == original["anchors"][0]["filters"] == filters
    assert "amount:42.10" in original["prompt"] and "Example private memo" in original["prompt"]


def test_queue_and_answer_events_never_include_text(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    reader, _ = token(admin_client, "read")
    request_id = create_request(admin_client)["id"]
    path = f"{QUEUE}/{request_id}"
    held = claim(admin_client, request_id, reader)
    assert (
        admin_client.post(
            f"{path}/answer",
            headers=reader,
            json={
                "claim_id": held["claim_id"],
                "text": "private answer",
            },
        ).status_code
        == 200
    )
    assert admin_client.post(f"{path}/reply", json={"text": "private follow-up"}).status_code == 200
    rows = db_session.scalars(
        select(Event)
        .where(
            Event.entity_id == UUID(request_id),
        )
        .order_by(Event.at)
    ).all()
    assert [event.type for event in rows] == [
        "agent_request.queued",
        "agent_request.answered",
        "agent_request.queued",
    ]
    assert [event.payload["follow_up"] for event in (rows[0], rows[2])] == [False, True]
    for row in rows:
        entry = event_catalog.get(row.type)
        assert entry is not None
        data = entry.project(db_session, row)
        assert data == row.payload
        assert set(data) == set(entry.payload_schema()["required"])


def test_encrypted_values_are_independently_readable(
    admin_client: TestClient, db_session: Session
) -> None:
    request_id = UUID(create_request(admin_client)["id"])
    row = db_session.get(AgentRequest, request_id)
    assert row is not None
    assert PERSON_WORDS not in row.prompt_enc.decode()
    assert PERSON_WORDS in crypto.decrypt(row.prompt_enc)
    row.prompt_enc = b"invalid"
    db_session.commit()
    output = admin_client.get(f"{QUEUE}/{request_id}").json()
    assert output["prompt"] is None
    assert output["entries"][0]["text"] == PERSON_WORDS
    assert (
        db_session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(
                AuditLog.action == "agent_request.create",
            )
        )
        == 1
    )


def test_budget_year_anchor_and_view(admin_client: TestClient) -> None:
    category = _account(admin_client, "Work supplies", "category_expense", category=True)
    year = str(today().year)
    budget = admin_client.post(
        "/budgets",
        json={
            "name": "Planning",
            "starts_on": f"{year}-01-01",
            "lines": [{"category": category["path"], "period": "monthly", "amount": "86.50"}],
        },
    )
    assert budget.status_code == 201, budget.text
    created = admin_client.post(
        QUEUE,
        json={
            "mode": "question",
            "text": "Why this target?",
            "anchors": [
                {
                    "kind": "budget_line",
                    "budget_id": budget.json()["id"],
                    "category": category["path"],
                    "period": year,
                }
            ],
            "view": {"route": "/budgets", "filters": {"mode": "year"}},
        },
    )
    assert created.status_code == 201, created.text
    request = created.json()
    assert request["anchors"][0]["label"] == f"Work supplies · {year}"
    assert request["view"] == {"route": "/budgets", "filters": {"mode": "year"}}
    assert f'"period": "{year}"' in request["prompt"]


def test_member_can_read_public_url(admin_client: TestClient, client: TestClient) -> None:
    member = {"email": "member@example.com", "password": "example-long-password"}
    add_person(**member)
    assert client.post("/auth/login", json=member).status_code == 200
    assert client.get("/config").status_code == 403
    result = client.get("/config/agent-ui")
    assert result.status_code == 200 and result.json()["public_url"].startswith("http")
    assert client.put("/config", json={"agent_ui_name": "New label"}).status_code == 403


def test_notify_only_delivers_committed_structural_changes(
    admin_client: TestClient, database_url: str
) -> None:
    import psycopg

    from purser.agent_ui.live_listener import CHANNEL, open_notice
    from purser.agent_ui.notify import notify
    from purser.db import get_sessionmaker

    dsn = database_url.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(dsn, autocommit=True) as listening:
        listening.execute("LISTEN purser_agent_ui")
        with get_sessionmaker()() as session:
            notify(session, "summary", {})
            session.rollback()
        assert list(listening.notifies(timeout=0.05, stop_after=1)) == []
        made = create_request(admin_client)
        (event,) = listening.notifies(timeout=2, stop_after=1)
        assert event.channel == CHANNEL
        assert made["id"] not in event.payload
        assert open_notice(event.payload) == {
            "type": "request",
            "id": made["id"],
            "status": "queued",
            "reason": "created",
        }


def test_mcp_claim_answer_and_change_record(
    admin_client: TestClient,
    db_session: Session,
    live_server,  # noqa: F811 (fixture)
) -> None:
    from tests.test_mcp import _mcp_call

    cash = _account(admin_client, "Example cash", "checking")
    category = _account(admin_client, "Supplies", "category_expense", category=True)
    tx = _transaction(admin_client, account=cash["path"], category=category["path"])
    request_id = create_request(
        admin_client,
        mode="change",
        text="Check the 742.67 item.",
        anchors=[
            {"kind": "transaction", "transaction_id": tx["id"], "account_id": cash["id"]},
            {
                "kind": "page",
                "route": "/transactions",
                "title": "Transactions",
                "filters": {"q": 'memo:"Check amount:" amount:"739561"'},
            },
        ],
    )["id"]
    reader, actor_id = token(admin_client, "read")
    raw = reader["Authorization"].removeprefix("Bearer ")
    (claimed,) = _mcp_call(
        live_server.url,
        raw,
        [
            ("claim_agent_request", {"id": request_id, "withhold": ["amount"]}),
        ],
    )
    assert "error" not in claimed, claimed
    assert "742.67" not in str(claimed)
    assert "739561" not in str(claimed)
    assert 'memo:"Check amount:"' in claimed["anchors"][1]["filters"]["q"]
    claim_id = claimed["claim_id"]
    quoted = "I looked up py_8k2mq4x7ra."
    status = _mcp_call(
        live_server.url,
        raw,
        [
            ("post_agent_activity", {"id": request_id, "claim_id": claim_id, "text": quoted}),
            (
                "answer_agent_request",
                {"id": request_id, "claim_id": claim_id, "text": quoted, "changes": []},
            ),
            ("agent_request_changes", {"id": request_id}),
        ],
    )
    assert status[0]["status"] == "claimed"
    assert status[1]["status"] == "answered"
    assert status[2]["reported"] == [] and status[2]["record"] == []
    entry = admin_client.get(f"{QUEUE}/{request_id}").json()["entries"][-1]
    assert entry["text"] == quoted
    audit_row = db_session.scalar(
        select(AuditLog).where(
            AuditLog.actor_token_id == actor_id,
            AuditLog.action == "mcp.answer_agent_request",
        )
    )
    assert audit_row is not None and audit_row.detail is not None
    assert quoted not in str(audit_row.detail)


def test_description_only_reference_respects_withhold(admin_client: TestClient) -> None:
    cash = _account(admin_client, "Example cash", "checking")
    category = _account(admin_client, "Supplies", "category_expense", category=True)
    description = "Example private posted description"
    tx = bank_text.post(
        admin_client,
        "/transactions",
        json={
            "account": cash["path"],
            "category": category["path"],
            "amount": "-43.40",
            "description": description,
            "status": "posted",
            "date": today().isoformat(),
        },
    )
    assert tx.status_code == 201, tx.text
    transaction_id = tx.json()["id"]
    reader, _ = token(admin_client, "read")
    request_id = create_request(admin_client, mode="change")["id"]
    path = f"{QUEUE}/{request_id}"
    held = claim(admin_client, request_id, reader)
    posted = admin_client.post(
        f"{path}/answer",
        headers=reader,
        json={
            "claim_id": held["claim_id"],
            "text": "See the transaction.",
            "refs": [{"kind": "transaction", "id": transaction_id}],
            "changes": [{"kind": "transaction", "id": transaction_id, "note": "Reviewed."}],
        },
    )
    assert posted.status_code == 200, posted.text
    paths = (
        (path, lambda result: result["entries"][-1]["refs"][0]["label"]),
        (f"{path}/changes", lambda result: result["reported"][0]["label"]),
    )
    for url, label in paths:
        assert label(admin_client.get(url, headers=reader).json()) == description
        result = admin_client.get(url, headers=reader, params={"withhold": "description"})
        assert result.status_code == 200, result.text
        assert label(result.json()) == "Transaction"


def test_complete_flat_edit_undo_and_no_void_hint_for_corrections(admin_client: TestClient) -> None:
    cash = _account(admin_client, "Example cash", "checking")
    original = _account(admin_client, "Supplies", "category_expense", category=True)
    alternate = _account(admin_client, "Materials", "category_expense", category=True)
    agent, _ = token(admin_client, "read", "write")
    request_id = create_request(admin_client, mode="change")["id"]
    path = f"{QUEUE}/{request_id}"
    claim(admin_client, request_id, agent)
    first = bank_text.post(
        admin_client,
        "/transactions",
        headers=agent,
        json={
            "account": cash["path"],
            "category": original["path"],
            "amount": "-21.00",
            "status": "posted",
            "date": today().isoformat(),
            "description": "Example manual transaction",
        },
    )
    assert first.status_code == 201, first.text
    tx_id = first.json()["id"]
    edit = admin_client.patch(
        f"/transactions/{tx_id}",
        headers=agent,
        json={
            "category": alternate["path"],
            "amount": "-34.00",
        },
    )
    assert edit.status_code == 200, edit.text
    data = admin_client.get(f"{path}/changes", headers=agent).json()
    hints = [row["undo"] for row in data["record"] if row["undo"]]
    void, restore = hints
    assert void["tool"] == "void_transaction"
    assert void["arguments"] == {
        "transaction_id": tx_id,
        "note": "Undo this manual transaction",
    }
    assert restore["tool"] == "update_transaction"
    assert restore["arguments"]["transaction_id"] == tx_id
    assert restore["arguments"]["category"] == original["path"]
    assert Decimal(restore["arguments"]["amount"]) == Decimal("-21.00")
    withheld = admin_client.get(f"{path}/changes", headers=agent, params={"withhold": "amount"})
    assert withheld.status_code == 200, withheld.text
    assert all(
        row["undo"] is None or row["undo"]["tool"] != "update_transaction"
        for row in withheld.json()["record"]
    )
    undo_args = {
        key: value for key, value in restore["arguments"].items() if key != "transaction_id"
    }
    undone = admin_client.patch(f"/transactions/{tx_id}", headers=agent, json=undo_args)
    assert undone.status_code == 200, undone.text
    assert Decimal(undone.json()["amount"]) == Decimal("-21.00")
    assert undone.json()["category_path"] == original["path"]


def test_budget_line_record_keeps_seasonal_targets_and_restores_them(
    admin_client: TestClient,
) -> None:
    category = _account(admin_client, "Example category", "category_expense", category=True)
    period_start = today().replace(day=1).isoformat()
    line = {"category": category["path"], "period": "monthly", "effective_from": period_start}
    made = admin_client.post(
        "/budgets",
        json={
            "name": "Example plan",
            "starts_on": period_start,
            "lines": [{**line, "amount": "86.50", "month_amounts": ["73.25"] + [None] * 11}],
        },
    )
    assert made.status_code == 201, made.text
    agent, _ = token(admin_client, "read", "write")
    request_id = create_request(admin_client, mode="change")["id"]
    claim(admin_client, request_id, agent)
    changed = admin_client.put(
        f"/budgets/{made.json()['id']}/lines",
        headers=agent,
        json={
            "lines": [{**line, "amount": "131.75", "month_amounts": ["137.25"] + [None] * 11}],
        },
    )
    assert changed.status_code == 200, changed.text
    path = f"{QUEUE}/{request_id}/changes"
    (row,) = admin_client.get(path, headers=agent).json()["record"]
    (summary,) = row["after"]["lines"]
    assert summary["category"] == category["path"] and summary["effective_from"] == period_start
    assert Decimal(summary["before"]["amount"]) == Decimal("86.50")
    assert Decimal(summary["amount"]) == Decimal("131.75")
    assert Decimal(summary["before"]["month_amounts"][0]) == Decimal("73.25")
    assert Decimal(summary["month_amounts"][0]) == Decimal("137.25")
    undo = row["undo"]
    assert undo["tool"] == "save_budget" and undo["arguments"]["budget"] == made.json()["id"]
    (restore,) = undo["arguments"]["lines"]
    assert restore["effective_from"] == period_start
    assert Decimal(restore["amount"]) == Decimal("86.50")
    assert Decimal(restore["month_amounts"][0]) == Decimal("73.25")
    assert (
        admin_client.put(
            f"/budgets/{made.json()['id']}/lines",
            headers=agent,
            json={
                "lines": [restore],
            },
        ).status_code
        == 200
    )
    (hidden, *_) = admin_client.get(path, headers=agent, params={"withhold": "amount"}).json()[
        "record"
    ]
    (line_hidden,) = hidden["after"]["lines"]
    assert "amount" not in line_hidden and "amount" not in line_hidden["before"]
    assert "month_amounts" not in line_hidden and "month_amounts" not in line_hidden["before"]
    assert hidden["undo"] is None


def test_poll_audited_after_the_throttle_window_preserves_presence(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    _, actor_id = token(admin_client, "read")
    actor = db_session.get(ApiToken, actor_id)
    assert actor is not None
    checkpoint = now() - timedelta(minutes=5, seconds=30)
    settings.hear(db_session, actor, now=checkpoint)
    settings.hear(db_session, actor, now=checkpoint + timedelta(seconds=59))
    finished = checkpoint + timedelta(seconds=61)
    db_session.add(
        AuditLog(
            at=finished,
            actor_token_id=actor_id,
            actor_kind="api",
            entity_type="agent_request",
            kind=audit.KIND_READ,
            action="GET /agent-requests",
            outcome="shared",
        )
    )
    db_session.commit()
    status = settings.agent(db_session)
    assert status.state == "connected" and status.last_heard_at == finished


def test_budget_labels_respect_description_withholding(admin_client: TestClient) -> None:
    category = _account(admin_client, "Example category", "category_expense", category=True)
    budget_name = "Example private plan name"
    made = admin_client.post(
        "/budgets",
        json={
            "name": budget_name,
            "lines": [{"category": category["path"], "amount": "86.50"}],
        },
    )
    assert made.status_code == 201, made.text
    budget_id = made.json()["id"]
    row = create_request(
        admin_client,
        mode="change",
        anchors=[
            {
                "kind": "budget_line",
                "budget_id": budget_id,
                "category": category["path"],
                "period": today().strftime("%Y-%m"),
            },
            {"kind": "chart", "chart": "budget", "budget_id": budget_id, "range": "1m"},
        ],
    )
    reader, _ = token(admin_client, "read")
    path = f"{QUEUE}/{row['id']}"
    held = claim(admin_client, row["id"], reader)
    assert budget_name in held["prompt"]
    ref = {"kind": "budget", "id": budget_id}
    answer = admin_client.post(
        f"{path}/answer",
        headers=reader,
        json={
            "claim_id": held["claim_id"],
            "text": "Reviewed the plan.",
            "refs": [ref],
            "changes": [{**ref, "note": "Reviewed."}],
        },
    )
    assert answer.status_code == 200, answer.text
    for url in (path, f"{path}/changes"):
        result = admin_client.get(url, headers=reader, params={"withhold": "description"})
        assert result.status_code == 200, result.text
        assert budget_name not in result.text
