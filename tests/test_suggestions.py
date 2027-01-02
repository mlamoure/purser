"""Suggestions inbox (issue #233, DESIGN decision 57): fingerprint upsert,
durable scoped rejection, snooze, deterministic accept, scope gates, the
propose-scope create_schedule path, digest section, and the legacy-row
migration helper."""

import threading
from datetime import date, timedelta
from decimal import Decimal
from time import monotonic, sleep
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

import purser.db
from purser import crypto, digest
from purser import suggestions as service
from purser.models import ApiToken, Suggestion
from tests.conftest import today


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    admin_client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    )
    admin_client.post(
        "/accounts",
        json={"name": "Example Card", "type": "credit_card", "path": "liabilities.card"},
    )
    admin_client.post(
        "/categories",
        json={"name": "Housing", "type": "category_expense", "path": "expenses.housing"},
    )


def _month_day(months_ago: int, day: int) -> date:
    """`day` of the month, `months_ago` whole months before its most recent
    occurrence on or before today. Anchoring on that occurrence keeps the
    newest seeded row under a month old whatever today's day of month is, so
    a monthly series never reads as lapsed (1.5 periods, #262)."""
    y, m = today().year, today().month
    if day > today().day:
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    m -= months_ago
    while m <= 0:
        y, m = y - 1, m + 12
    return date(y, m, day)


def _seed_recurring(engine: Engine, payee: str, months: tuple[int, ...] = (2, 1, 0)) -> None:
    """Monthly import rows for a payee on checking (the detector's food)."""
    with engine.begin() as conn:
        account_id = conn.execute(
            text("SELECT id FROM accounts WHERE path = 'assets.checking'")
        ).scalar_one()
        cat_id = (
            conn.execute(
                text("SELECT id FROM accounts WHERE path = 'expenses.uncategorized'")
            ).scalar_one_or_none()
            or conn.execute(
                text(
                    "INSERT INTO accounts (name, type, is_virtual, path) VALUES "
                    "('Uncat', 'category_expense', true, 'expenses.uncategorized') RETURNING id"
                )
            ).scalar_one()
        )
        payee_id = conn.execute(
            text("INSERT INTO payees (name_enc, name_bidx) VALUES (:ne, :nb) RETURNING id"),
            {"ne": crypto.encrypt(payee), "nb": crypto.blind_index(payee.lower())},
        ).scalar_one()
        for months_ago in months:
            d = _month_day(months_ago, 15)
            tx_id = conn.execute(
                text(
                    "INSERT INTO transactions"
                    " (date, payee_id, description_enc, status, origin) "
                    "VALUES (:d, :p, :desc, 'posted', 'import') RETURNING id"
                ),
                {"d": d, "p": payee_id, "desc": crypto.encrypt(payee.upper())},
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO postings (transaction_id, account_id, amount) VALUES "
                    "(:tx, :acct, -15.99), (:tx, :cat, 15.99)"
                ),
                {"tx": tx_id, "acct": account_id, "cat": cat_id},
            )


def _detect(client: TestClient) -> dict[str, object]:
    resp = client.post("/schedules/detect")
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


class TestInbox:
    def test_detection_lands_a_suggestion_with_evidence_and_upserts(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _seed_recurring(migrated_engine, "Netflix")
        first = _detect(client)
        assert first["created"] == 1
        sid = first["suggestions"][0]["suggestion_id"]  # type: ignore[index]
        row = client.get(f"/suggestions/{sid}").json()
        assert row["kind"] == "schedule" and row["status"] == "open"
        assert row["source"] == "detected"
        assert row["draft"]["account"] == "assets.checking"
        assert row["draft"]["payee"] == "Netflix"
        assert row["draft"]["amount_type"] == "fixed"  # steady amount (#234)
        assert row["draft"]["category"] == "expenses.uncategorized"
        assert Decimal(row["draft"]["amount"]) == Decimal("-15.99")
        assert row["evidence"]["cadence"] == "monthly"
        assert len(row["evidence"]["occurrences"]) == 3
        assert row["evidence"]["gaps"]["misses"] == 0
        assert row["evidence_summary"]["amount_range"] == {"low": "-15.99", "high": "-15.99"}
        assert Decimal(row["confidence"]) == Decimal("0.750")
        assert "Netflix" in row["headline"]

        again = _detect(client)
        assert again["created"] == 0 and again["refreshed"] == 1
        assert client.get("/suggestions").json()[0]["seen_count"] == 2
        assert len(client.get("/suggestions").json()) == 1

    def test_reject_is_durable_and_counterparty_scope_covers_the_pair(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _seed_recurring(migrated_engine, "Spotify")
        sid = _detect(client)["suggestions"][0]["suggestion_id"]  # type: ignore[index]
        rejected = client.post(
            f"/suggestions/{sid}/decide",
            json={"decision": "reject", "reject_scope": "counterparty", "note": "not a bill"},
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["suggestion"]["status"] == "rejected"
        assert rejected.json()["schedule"] is None
        assert _detect(client)["suggestions"] == []
        assert client.get("/suggestions").json() == []
        assert client.get("/suggestions", params={"status": "rejected"}).json()[0]["id"] == sid
        # Deciding twice is refused.
        assert (
            client.post(f"/suggestions/{sid}/decide", json={"decision": "accept"}).status_code
            == 422
        )

    def test_snooze_hides_until_the_date_and_never_auto_accepts(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _seed_recurring(migrated_engine, "Hulu")
        sid = _detect(client)["suggestions"][0]["suggestion_id"]  # type: ignore[index]
        snoozed = client.post(f"/suggestions/{sid}/decide", json={"decision": "snooze"})
        assert snoozed.status_code == 200, snoozed.text
        assert snoozed.json()["suggestion"]["status"] == "open"
        until = date.fromisoformat(snoozed.json()["suggestion"]["snooze_until"])
        assert until == today() + timedelta(days=30)
        assert client.get("/suggestions").json() == []
        assert len(client.get("/suggestions", params={"include_snoozed": True}).json()) == 1
        # Past date -> 422; the row is still open and still not a schedule.
        assert (
            client.post(
                f"/suggestions/{sid}/decide",
                json={"decision": "snooze", "snooze_until": today().isoformat()},
            ).status_code
            == 422
        )
        assert client.get("/schedules").json() == []

    def test_accept_applies_the_draft_deterministically(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _seed_recurring(migrated_engine, "Gym")
        sid = _detect(client)["suggestions"][0]["suggestion_id"]  # type: ignore[index]
        draft = client.get(f"/suggestions/{sid}").json()["draft"]
        accepted = client.post(f"/suggestions/{sid}/decide", json={"decision": "accept"})
        assert accepted.status_code == 200, accepted.text
        schedule = accepted.json()["schedule"]
        assert schedule["status"] == "active"
        assert schedule["source"] == "detected"
        assert schedule["rrule"] == draft["rrule"]
        assert schedule["dtstart"] == draft["dtstart"]
        assert Decimal(schedule["amount"]) == Decimal(draft["amount"])
        assert schedule["amount_type"] == draft["amount_type"]
        assert accepted.json()["suggestion"]["result_entity_id"] == schedule["id"]
        # Materialized right away; the pattern is now covered, so detection
        # is quiet even though the rows are still there.
        assert client.get(f"/schedules/{schedule['id']}").json()["instances"]
        assert _detect(client)["suggestions"] == []

    def test_edit_then_accept_validates_through_the_draft_schema(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _seed_recurring(migrated_engine, "Water Co")
        sid = _detect(client)["suggestions"][0]["suggestion_id"]  # type: ignore[index]
        bad = client.post(
            f"/suggestions/{sid}/decide",
            json={"decision": "edit_then_accept", "edits": {"rrule": "FREQ=HOURLY"}},
        )
        assert bad.status_code == 422
        assert client.get("/schedules").json() == []
        unknown = client.post(
            f"/suggestions/{sid}/decide",
            json={"decision": "edit_then_accept", "edits": {"colour": "blue"}},
        )
        assert unknown.status_code == 422
        good = client.post(
            f"/suggestions/{sid}/decide",
            json={
                "decision": "edit_then_accept",
                "edits": {
                    "name": "Water bill",
                    "amount_type": "fixed",
                    "amount": "-42.00",
                    "category": "expenses.housing",
                },
            },
        )
        assert good.status_code == 200, good.text
        schedule = good.json()["schedule"]
        assert schedule["name"] == "Water bill"
        assert schedule["amount_type"] == "fixed"
        assert Decimal(schedule["amount"]) == Decimal("-42.00")
        assert good.json()["suggestion"]["draft"]["name"] == "Water bill"  # the applied draft

    def test_propose_true_create_schedule_is_a_suggestion(
        self, seeded: None, client: TestClient
    ) -> None:
        agent = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
        headers = {"Authorization": f"Bearer {agent.json()['token']}"}
        body = {
            "name": "Internet",
            "account": "assets.checking",
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=3",
            "amount": "-80.00",
            "payee": "Comcast",
            "propose": True,
        }
        first = client.post("/schedules", json=body, headers=headers)
        assert first.status_code == 201, first.text
        assert first.json()["status"] == "proposed"
        sid = first.json()["suggestion_id"]
        # The same proposal again refreshes the row rather than duplicating.
        second = client.post("/schedules", json=body, headers=headers)
        assert second.json()["suggestion_id"] == sid
        inbox = client.get("/suggestions").json()
        assert [r["id"] for r in inbox] == [sid]
        assert inbox[0]["source"] == "agent"
        assert inbox[0]["seen_count"] == 2
        # A read-only token cannot decide; a write principal can.
        reader = client.post("/tokens", json={"name": "reader", "scopes": ["read"]})
        denied = client.post(
            f"/suggestions/{sid}/decide",
            json={"decision": "accept"},
            headers={"Authorization": f"Bearer {reader.json()['token']}"},
        )
        assert denied.status_code == 403
        accepted = client.post(f"/suggestions/{sid}/decide", json={"decision": "accept"})
        assert accepted.json()["schedule"]["source"] == "agent"
        assert accepted.json()["schedule"]["status"] == "active"

    def test_an_agent_proposal_has_no_confidence_and_keeps_its_note(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """#250: a proposal was stored at confidence 1.000, so its card said
        "100% sure" with nothing behind it. Nothing scores an agent's
        proposal, so it carries NULL and sorts after scored rows; the note the
        agent attaches is its evidence, encrypted with the rest."""
        _seed_recurring(migrated_engine, "Netflix")
        assert _detect(client)["created"] == 1
        agent = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
        headers = {"Authorization": f"Bearer {agent.json()['token']}"}
        note = "Statement 2026-09: Example Fiber internet, 80.00 due on the 3rd"
        proposed = client.post(
            "/schedules",
            json={
                "name": "Internet",
                "account": "assets.checking",
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=3",
                "amount": "-80.00",
                "payee": "Example Fiber",
                "note": f"  {note}  ",
                "propose": True,
            },
            headers=headers,
        )
        assert proposed.status_code == 201, proposed.text
        sid = proposed.json()["suggestion_id"]

        detected, agents = client.get("/suggestions").json()
        assert detected["source"] == "detected" and detected["confidence"] is not None
        assert (agents["id"], agents["source"], agents["confidence"]) == (sid, "agent", None)
        assert agents["evidence_summary"]["note"] == note
        assert "note" not in detected["evidence_summary"]
        assert client.get(f"/suggestions/{sid}").json()["evidence"] == {"note": note}
        with migrated_engine.connect() as conn:
            stored = conn.execute(
                text("SELECT evidence_enc, confidence FROM suggestions WHERE id = :id"),
                {"id": sid},
            ).one()
        assert stored.confidence is None
        assert note.encode() not in bytes(stored.evidence_enc)
        (created,) = client.get(
            "/audit", params={"action": "suggestion.create", "entity_id": sid}
        ).json()["items"]
        assert created["before_after"]["after"]["confidence"] is None
        events = client.get("/events", params={"type": "suggestion.created"}).json()
        assert [e["payload"]["confidence"] for e in events if e["entity_id"] == sid] == [None]

    def test_a_note_past_200_characters_is_refused(self, seeded: None, client: TestClient) -> None:
        agent = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
        headers = {"Authorization": f"Bearer {agent.json()['token']}"}
        body = {
            "name": "Internet",
            "account": "assets.checking",
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=3",
            "amount": "-80.00",
            "payee": "Example Fiber",
            "note": "x" * 201,
        }
        assert client.post("/schedules", json=body, headers=headers).status_code == 422
        # The service enforces the same bound for MCP, which has no request model.
        assert service.agent_note("x" * 200) == "x" * 200
        assert service.agent_note("   ") is None
        with pytest.raises(service.SuggestionError, match="200 characters or fewer"):
            service.agent_note("x" * 201)
        assert client.get("/suggestions").json() == []

    def test_a_proposal_for_a_scheduled_payee_or_counterparty_is_refused(
        self, seeded: None, client: TestClient
    ) -> None:
        """#250: an agent could land an open duplicate of a payee the account
        already has a schedule for. The propose path now refuses it, naming
        the schedule, and lands nothing; a direct create is unaffected."""
        internet = {
            "name": "Internet",
            "account": "assets.checking",
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=3",
            "amount": "-80.00",
            "payee": "Example Fiber",
        }
        card = {
            "name": "Card payment",
            "account": "assets.checking",
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=20",
            "amount": "-500.00",
            "counterparty_account": "liabilities.card",
        }
        made = {}
        for body in (internet, card):
            resp = client.post("/schedules", json=body)
            assert resp.status_code == 201, resp.text
            made[body["name"]] = resp.json()["id"]
        agent = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
        headers = {"Authorization": f"Bearer {agent.json()['token']}"}

        # A different name and amount for the same payee is still the payee.
        again = client.post(
            "/schedules",
            json={
                **internet,
                "propose": True,
                "name": "Fiber",
                "amount": "-85.00",
                "payee": "EXAMPLE FIBER",
            },
            headers=headers,
        )
        assert again.status_code == 422, again.text
        detail = again.json()["detail"]
        assert "assets.checking already has a schedule for EXAMPLE FIBER" in detail
        assert f"'Internet' (active, id {made['Internet']})" in detail
        transfer = client.post(
            "/schedules",
            json={**card, "name": "Example Card autopay", "propose": True},
            headers=headers,
        )
        assert transfer.status_code == 422, transfer.text
        assert "already has a schedule for liabilities.card" in transfer.json()["detail"]
        assert f"'Card payment' (active, id {made['Card payment']})" in transfer.json()["detail"]
        assert client.get("/suggestions").json() == []
        assert client.get("/audit", params={"action": "suggestion.create"}).json()["items"] == []

        # A paused schedule still covers its payee.
        assert client.post(f"/schedules/{made['Internet']}/pause").status_code == 200
        paused = client.post("/schedules", json={**internet, "propose": True}, headers=headers)
        assert paused.status_code == 422
        assert "(paused," in paused.json()["detail"]
        # Another payee on the same account still proposes.
        other = client.post(
            "/schedules",
            json={**internet, "name": "Water", "payee": "Example Water", "propose": True},
            headers=headers,
        )
        assert other.status_code == 201, other.text

    def test_digest_and_recurring_carry_the_open_count(
        self, seeded: None, client: TestClient, migrated_engine: Engine, db_session: Session
    ) -> None:
        _seed_recurring(migrated_engine, "Netflix")
        _seed_recurring(migrated_engine, "Spotify")
        assert _detect(client)["created"] == 2
        block = digest.whats_new(db_session)["suggestions"]
        assert block["open"] == 2
        assert len(block["top"]) == 2
        assert all("headline" in t for t in block["top"])


class TestHeadlineNames:
    """#552: a headline reads accounts by the names people know them by, in
    every rendering — the inbox (REST and MCP serialize), the propose and
    detect responses and the digest — while the draft keeps the paths accept
    applies and other calls take."""

    def test_a_detected_schedule_names_its_account(
        self, seeded: None, client: TestClient, migrated_engine: Engine, db_session: Session
    ) -> None:
        _seed_recurring(migrated_engine, "Netflix")
        detected = _detect(client)
        expected = "Netflix: monthly -15.99 on Checking with Netflix"  # a steady amount
        assert detected["suggestions"][0]["headline"] == expected  # type: ignore[index]
        (row,) = client.get("/suggestions").json()
        assert row["headline"] == expected
        assert (row["draft"]["account"], row["draft"]["category"]) == (
            "assets.checking",
            "expenses.uncategorized",
        )
        (top,) = digest.whats_new(db_session)["suggestions"]["top"]
        assert top["headline"] == expected

    def test_a_proposed_transfer_names_both_accounts(
        self, seeded: None, client: TestClient
    ) -> None:
        agent = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
        proposed = client.post(
            "/schedules",
            json={
                "name": "Card payment",
                "account": "assets.checking",
                "counterparty_account": "liabilities.card",
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=20",
                "amount": "-500.00",
                "propose": True,
            },
            headers={"Authorization": f"Bearer {agent.json()['token']}"},
        )
        assert proposed.status_code == 201, proposed.text
        expected = "Card payment: monthly -500.00 on Checking with Example Card"
        assert proposed.json()["headline"] == expected
        (row,) = client.get("/suggestions").json()
        assert row["headline"] == expected
        assert row["draft"]["counterparty_account"] == "liabilities.card"

    def test_only_an_estimated_amount_is_marked(self, seeded: None, client: TestClient) -> None:
        """#556: an estimate reads "≈ 95.00" with U+2212 for its minus (U+2248,
        a space, then the amount with a real minus sign), the mark the Purser UI and the widgets
        show; a fixed amount stays a plain decimal string."""
        agent = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
        headers = {"Authorization": f"Bearer {agent.json()['token']}"}
        headlines = []
        for name, amount in (("Electric", "-95.004"), ("Payroll", "1200.00")):
            proposed = client.post(
                "/schedules",
                json={
                    "name": name,
                    "account": "assets.checking",
                    "rrule": "FREQ=MONTHLY;BYMONTHDAY=3",
                    "amount_type": "estimated",
                    "estimate_basis": "rolling_avg_3",
                    "amount": amount,
                    "propose": True,
                },
                headers=headers,
            )
            assert proposed.status_code == 201, proposed.text
            headlines.append(proposed.json()["headline"])
        assert headlines == [
            "Electric: monthly \u2248 \u221295.00 on Checking with Electric",
            "Payroll: monthly \u2248 1200.00 on Checking with Payroll",
        ]
        assert service.estimate_text(Decimal("-0.001")) == "\u2248 0.00"  # no minus on zero

    def test_a_path_no_account_carries_reads_as_words(self, db_session: Session) -> None:
        """A path with no account behind it (a deleted category, a system
        account) reads as its last label, never raw — like the Purser UI."""
        names = service.AccountNames(db_session)
        assert names("equity.securities") == "Securities"
        assert names("expenses.home_repair") == "Home repair"
        assert names(None) == ""
        assert service.path_leaf_label("assets.my-old_card") == "My old card"


class TestTheLostRace:
    def test_an_agent_proposal_racing_the_detector_keeps_its_draft_and_note(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """#386 review round 2, item 7: the nightly detector and an agent's
        proposal for the same account and payee race to one fingerprint. The
        agent's insert waits for the detector's and then finds that row; like
        a proposal arriving after the detector committed, it refreshes the
        row with the agent's draft and note — never a 201 for a row that
        silently dropped them."""
        from purser import schedules
        from tests.test_transfer_pair_suggestions import _waiting_on_a_lock

        _seed_recurring(migrated_engine, "Netflix")
        agent = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
        headers = {"Authorization": f"Bearer {agent.json()['token']}"}
        note = "Statement 2026-10: Netflix Premium, 22.99 from next month"
        body = {
            "name": "Streaming plan",
            "account": "assets.checking",
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=15",
            "amount": "-22.99",
            "payee": "Netflix",
            "note": note,
            "propose": True,  # a per-call choice since #436, not a token scope
        }
        responses: list[Any] = []
        with purser.db.get_sessionmaker()() as detector:
            (row,) = schedules.detect_schedules(detector, actor_token_id=None)
            detected_id = str(row.id)  # inserted, not committed yet
            thread = threading.Thread(
                target=lambda: responses.append(
                    client.post("/schedules", json=body, headers=headers)
                ),
                daemon=True,
            )
            thread.start()
            deadline = monotonic() + 30
            while not _waiting_on_a_lock(migrated_engine):
                assert thread.is_alive() and monotonic() < deadline, "the agent never waited"
                sleep(0.05)
            detector.commit()
        thread.join(timeout=30)

        (proposed,) = responses
        assert proposed.status_code == 201, proposed.text
        assert proposed.json()["suggestion_id"] == detected_id
        stored = client.get(f"/suggestions/{detected_id}").json()
        assert (stored["draft"]["name"], stored["draft"]["amount"]) == ("Streaming plan", "-22.99")
        assert stored["evidence"] == {"note": note}
        assert stored["seen_count"] == 2
        created = client.get("/events", params={"type": "suggestion.created"}).json()
        assert [e["entity_id"] for e in created] == [detected_id]


class TestFingerprint:
    @settings(
        max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
    )
    @given(
        key_a=st.text(min_size=1, max_size=30),
        key_b=st.text(min_size=1, max_size=30),
    )
    def test_fingerprint_is_stable_and_distinguishes_counterparties(
        self, key_a: str, key_b: str
    ) -> None:
        import uuid

        account = uuid.UUID(int=1)
        assert service.schedule_fingerprint(account, key_a) == service.schedule_fingerprint(
            account, key_a
        )
        if key_a != key_b:
            assert service.schedule_fingerprint(account, key_a) != service.schedule_fingerprint(
                account, key_b
            )
        assert service.schedule_fingerprint(
            uuid.UUID(int=2), key_a
        ) != service.schedule_fingerprint(account, key_a)


class TestServiceGuards:
    def test_decide_requires_write_scope(
        self, seeded: None, client: TestClient, migrated_engine: Engine, db_session: Session
    ) -> None:
        _seed_recurring(migrated_engine, "Netflix")
        sid = _detect(client)["suggestions"][0]["suggestion_id"]  # type: ignore[index]
        import uuid

        proposer = db_session.execute(
            text("SELECT id FROM api_tokens LIMIT 1")
        ).scalar_one()  # any row; scopes are what matter
        token = db_session.get(ApiToken, proposer)
        assert token is not None
        token.scopes = ["read"]
        with pytest.raises(service.SuggestionError, match="write"):
            service.decide(db_session, suggestion_id=uuid.UUID(sid), decision="accept", token=token)
        db_session.rollback()
        assert db_session.get(Suggestion, uuid.UUID(sid)) is not None


def _one_sided(engine: Engine, *, account_path: str, amount: str, on: date, payee: str) -> str:
    """A posted one-sided bank row on an account (import origin)."""
    with engine.begin() as conn:
        account_id = conn.execute(
            text("SELECT id FROM accounts WHERE path = :p"), {"p": account_path}
        ).scalar_one()
        cat_id = (
            conn.execute(
                text("SELECT id FROM accounts WHERE path = 'expenses.uncategorized'")
            ).scalar_one_or_none()
            or conn.execute(
                text(
                    "INSERT INTO accounts (name, type, is_virtual, path) VALUES "
                    "('Uncat', 'category_expense', true, 'expenses.uncategorized') RETURNING id"
                )
            ).scalar_one()
        )
        payee_id = (
            conn.execute(
                text("SELECT id FROM payees WHERE name_bidx = :nb"),
                {"nb": crypto.blind_index(payee.lower())},
            ).scalar_one_or_none()
            or conn.execute(
                text("INSERT INTO payees (name_enc, name_bidx) VALUES (:ne, :nb) RETURNING id"),
                {"ne": crypto.encrypt(payee), "nb": crypto.blind_index(payee.lower())},
            ).scalar_one()
        )
        tx_id = conn.execute(
            text(
                "INSERT INTO transactions (date, payee_id, description_enc, status, origin) "
                "VALUES (:d, :p, :desc, 'posted', 'import') RETURNING id"
            ),
            {"d": on, "p": payee_id, "desc": crypto.encrypt(payee.upper())},
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO postings (transaction_id, account_id, amount) VALUES "
                "(:tx, :acct, :amt), (:tx, :cat, :neg)"
            ),
            {
                "tx": tx_id,
                "acct": account_id,
                "cat": cat_id,
                "amt": Decimal(amount),
                "neg": -Decimal(amount),
            },
        )
    return str(tx_id)


class TestDetectionV2:
    """Detection v2 through the service (#234): transfers by counterparty,
    the new-liability scan, account scoping, the MCP tool."""

    def test_merged_card_payments_become_a_transfer_suggestion(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        # Four monthly payments, each linked into a merged transfer, varying
        # 3x — a transfer schedule with the card as counterparty, sized from
        # the card: what it owes now, as it has no closing day.
        for months_ago, amount in ((3, "2100.00"), (2, "6400.00"), (1, "3300.00"), (0, "5050.00")):
            on = _month_day(months_ago, 5)
            out_id = _one_sided(
                migrated_engine,
                account_path="assets.checking",
                amount=f"-{amount}",
                on=on,
                payee="EXAMPLE AUTOPAY",
            )
            in_id = _one_sided(
                migrated_engine,
                account_path="liabilities.card",
                amount=amount,
                on=on,
                payee="PAYMENT THANK YOU",
            )
            merged = client.post(
                "/matching/confirm-transfer", json={"outgoing_id": out_id, "incoming_id": in_id}
            )
            assert merged.status_code == 200, merged.text

        result = _detect(client)
        assert result["created"] == 1
        sid = result["suggestions"][0]["suggestion_id"]  # type: ignore[index]
        row = client.get(f"/suggestions/{sid}").json()
        assert row["draft"]["account"] == "assets.checking"
        assert row["draft"]["counterparty_account"] == "liabilities.card"
        assert row["draft"]["category"] is None
        assert row["draft"]["rrule"] == "FREQ=MONTHLY;BYMONTHDAY=5"
        assert row["draft"]["amount_type"] == "estimated"
        assert row["draft"]["amount_from"] == "current_balance"
        assert (row["draft"]["estimate_from"], row["draft"]["estimate_count"]) == ("average", 6)
        assert row["evidence"]["amount"]["low"] == "-6400.0000"
        assert row["source"] == "detected"
        # Only the payer's side is proposed — never a mirror on the card.
        assert len(client.get("/suggestions", params={"kind": "schedule"}).json()) == 1
        assert row["draft"]["dtstart"] == _month_day(0, 5).isoformat()
        # The manual confirms file no rule card (decision 241): a link makes
        # its rule only when asked (create_rule).
        assert {c["kind"] for c in client.get("/suggestions").json()} <= {"schedule"}

    def test_new_liability_scans_one_sided_payments_that_name_it(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        admin_client.post(
            "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
        )
        for months_ago in (2, 1, 0):
            _one_sided(
                migrated_engine,
                account_path="assets.checking",
                amount="-1455.48",
                on=_month_day(months_ago, 22),
                payee="REWARDS EPAYMENT",
            )
            _one_sided(  # unrelated recurring inflow that must NOT be swept in
                migrated_engine,
                account_path="assets.checking",
                amount="2242.96",
                on=_month_day(months_ago, 6),
                payee="EXAMPLE CORP PAYROLL",
            )
        # Adding the card is the trigger: its payments already sit on checking.
        created = admin_client.post(
            "/accounts",
            json={"name": "Rewards Card", "type": "credit_card", "path": "liabilities.rewards"},
        )
        assert created.status_code == 201, created.text
        inbox = admin_client.get("/suggestions").json()
        assert len(inbox) == 1
        row = inbox[0]
        assert row["source"] == "account_added"
        assert row["draft"]["account"] == "assets.checking"
        assert row["draft"]["counterparty_account"] == "liabilities.rewards"
        assert row["draft"]["amount_type"] == "fixed"
        assert Decimal(row["draft"]["amount"]) == Decimal("-1455.48")
        # A checking account added later scans nothing (not a liability),
        # and the same card mapped again re-suggests nothing new.
        admin_client.post(
            "/accounts", json={"name": "Savings", "type": "savings", "path": "assets.savings"}
        )
        assert len(admin_client.get("/suggestions").json()) == 1

    def test_account_scoping(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _seed_recurring(migrated_engine, "Netflix")
        client.post(
            "/accounts", json={"name": "Savings", "type": "savings", "path": "assets.savings"}
        )
        for months_ago in (2, 1, 0):
            _one_sided(
                migrated_engine,
                account_path="assets.savings",
                amount="-9.99",
                on=_month_day(months_ago, 10),
                payee="Spotify",
            )
        # REST detect is global; the service scopes by account.
        from purser import schedules as schedules_service
        from purser.db import get_sessionmaker

        with get_sessionmaker()() as session:
            only_savings = schedules_service.detect_schedules(
                session, actor_token_id=None, account_ref="assets.savings"
            )
            names = {r.draft["name"] for r in only_savings}
            session.rollback()
        assert names == {"Spotify"}
        assert _detect(client)["created"] == 2

    def test_nightly_job_registered(self) -> None:
        from purser import scheduler as scheduler_module

        scheduler_module._JOBS.clear()
        scheduler_module._register_builtin_jobs()
        times = {job_id: cron for job_id, cron, _ in scheduler_module._JOBS}
        assert times["schedules.detect_daily"] == {"hour": 7, "minute": 5}


class TestAttentionLifecycle:
    def test_lapsed_detector_card_is_hidden_then_withdrawn_and_can_reopen(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from purser import clock

        _seed_recurring(migrated_engine, "Example Subscription")
        sid = _detect(client)["suggestions"][0]["suggestion_id"]
        today = clock.ledger_today()
        monkeypatch.setattr(clock, "ledger_today", lambda: today + timedelta(days=100))
        assert client.get("/suggestions").json() == []
        assert client.get("/suggestions/counts").json()["total"] == 0
        assert client.get(f"/suggestions/{sid}").json()["status"] == "open"
        refused = client.post(f"/suggestions/{sid}/decide", json={"decision": "accept"})
        assert refused.status_code == 422 and "stale" in refused.text
        _detect(client)
        assert client.get(f"/suggestions/{sid}").json()["status"] == "withdrawn"
        actions = client.get("/audit", params={"action": "suggestion.withdraw"}).json()["items"]
        assert any(str(row["entity_id"]) == sid for row in actions)
        monkeypatch.setattr(clock, "ledger_today", lambda: today)
        _detect(client)
        assert client.get(f"/suggestions/{sid}").json()["status"] == "open"
        assert client.get("/suggestions/counts").json()["total"] == 1

    def test_scoped_scan_preserves_other_account_proposals(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        db_session: Session,
    ) -> None:
        from purser import schedules

        _seed_recurring(migrated_engine, "Example Membership")
        sid = _detect(client)["suggestions"][0]["suggestion_id"]
        schedules.detect_schedules(db_session, account_ref="liabilities.card", actor_token_id=None)
        db_session.commit()
        assert client.get(f"/suggestions/{sid}").json()["status"] == "open"

    def test_changed_latest_price_is_proposed_with_warning(
        self,
        seeded: None,
        db_session: Session,
    ) -> None:
        from sqlalchemy import select

        from purser import schedules
        from purser.core import recurrence
        from purser.models import Account, Payee

        account = db_session.scalar(select(Account).where(Account.path == "assets.checking"))
        assert account is not None
        payee = Payee(name="Example Membership", name_bidx=crypto.blind_index("example membership"))
        db_session.add(payee)
        db_session.flush()
        occurrences = [
            recurrence.Occurrence(date=_month_day(n, 15), amount=Decimal("-8" if n else "-25"))
            for n in reversed(range(5))
        ]
        group = schedules._Group(
            account=account, counterparty=None, payee=payee, occurrences=occurrences
        )
        detected = recurrence.detect(occurrences, today=today())
        assert detected is not None
        draft, evidence = schedules._draft_and_evidence(group, detected)
        assert draft.amount == Decimal("-25") and draft.amount_type == "fixed"
        assert evidence["amount"]["price_changed"] is True


def test_attention_exposes_schedule_certainty_and_account(
    seeded: None,
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    _seed_recurring(migrated_engine, "Example Utility")
    sid = _detect(client)["suggestions"][0]["suggestion_id"]
    accepted = client.post(f"/suggestions/{sid}/decide", json={"decision": "accept"})
    assert accepted.status_code == 200, accepted.text
    schedule = accepted.json()["schedule"]
    schedule_id = schedule["id"]
    rows = client.get("/matching/unmatched", params={"direction": "expected"}).json()
    instances = [r for r in rows if r["schedule_id"] == schedule_id]
    assert instances
    for row in instances:
        assert row["account_path"] == "assets.checking"
        assert row["account_name"] == "Checking"
        assert row["schedule_status"] == "active"
        # Accepted, the detected rule is declared (decision 144): its amount
        # is an estimate only when the accepted draft estimates it.
        assert row["amount_estimated"] is (schedule["amount_type"] == "estimated")
        assert row["date_estimated"] is (schedule["date_type"] == "estimated")


def _schedule_card(client: TestClient, payee: str) -> dict[str, Any]:
    rows = client.get("/suggestions", params={"kind": "schedule"}).json()
    (row,) = [r for r in rows if r["draft"]["payee"] == payee]
    return dict(client.get(f"/suggestions/{row['id']}").json())


class TestScheduleCardFigures:
    """#1189: a recommended schedule is drafted at an amount and a day its
    bill had, and its card's figures come from one set of occurrences."""

    def test_a_fixed_draft_uses_the_latest_charge_and_says_what_it_was(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        # A yearly membership: 120.00 a year ago, 126.00 now. The median,
        # 123.00, was never charged.
        transaction_ids = [
            _one_sided(
                migrated_engine,
                account_path="assets.checking",
                amount=amount,
                on=_month_day(months_ago, 15),
                payee="Example Gym",
            )
            for months_ago, amount in ((12, "-120.00"), (0, "-126.00"))
        ]
        _detect(client)
        card = _schedule_card(client, "Example Gym")
        assert card["draft"]["amount_type"] == "fixed"
        assert Decimal(card["draft"]["amount"]) == Decimal("-126.00")
        summary = card["evidence_summary"]
        assert summary["earlier_amount_range"] == {"low": "-120.00", "high": "-120.00"}
        # The evidence keeps the range and the median.
        assert summary["amount_range"] == {"low": "-126.00", "high": "-120.00"}
        assert Decimal(card["evidence"]["amount"]["typical"]) == Decimal("-123.00")
        rows = client.get("/suggestions", params={"kind": "schedule", "attention": True}).json()
        (attention_card,) = [row for row in rows if row["id"] == card["id"]]
        assert attention_card["attention_cadence"] == "Yearly"
        assert attention_card["attention_next_date"] > today().isoformat()
        charges = attention_card["attention_charges"]
        assert [charge["transaction_id"] for charge in charges] == transaction_ids
        assert [charge["account"] for charge in charges] == ["Checking", "Checking"]
        assert [Decimal(charge["amount"]) for charge in charges] == [
            Decimal("-120"),
            Decimal("-126"),
        ]
        assert [charge["date"] for charge in charges] == [
            _month_day(12, 15).isoformat(),
            _month_day(0, 15).isoformat(),
        ]

    def test_an_estimated_draft_shows_what_its_basis_gives_on_day_one(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        # A bill that rose from about 100 to about 120 six months ago: the
        # twelve-month median is 110, the last three average 121.
        amounts = [
            "-100.00", "-102.00", "-98.00", "-101.00", "-99.00", "-100.00",
            "-118.00", "-122.00", "-120.00", "-119.00", "-121.00", "-123.00",
        ]  # fmt: skip
        for months_ago, amount in zip(range(11, -1, -1), amounts, strict=True):
            _one_sided(
                migrated_engine,
                account_path="assets.checking",
                amount=amount,
                on=_month_day(months_ago, 15),
                payee="Example Water",
            )
        _detect(client)
        card = _schedule_card(client, "Example Water")
        assert card["draft"]["amount_type"] == "estimated"
        assert card["draft"]["estimate_basis"] == "rolling_avg_3"
        assert Decimal(card["draft"]["amount"]) == Decimal("-121.00")
        # Accepted, the schedule's first instance is the amount the card showed.
        accepted = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert accepted.status_code == 200, accepted.text
        schedule = client.get(f"/schedules/{accepted.json()['schedule']['id']}").json()
        assert schedule["instances"]
        assert all(Decimal(i["amount"]) == Decimal("-121.00") for i in schedule["instances"])

    def test_every_figure_comes_from_the_same_day_totals_uncapped(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        # Thirteen months of a payee that charges two rows a day.
        for months_ago in range(12, -1, -1):
            for amount in ("-4.91", "-44.58"):
                _one_sided(
                    migrated_engine,
                    account_path="assets.checking",
                    amount=amount,
                    on=_month_day(months_ago, 20),
                    payee="Example Phone",
                )
        _detect(client)
        card = _schedule_card(client, "Example Phone")
        summary = card["evidence_summary"]
        assert summary["count"] == 13
        assert summary["first"] == _month_day(12, 20).isoformat()
        assert summary["last"] == _month_day(0, 20).isoformat()
        assert summary["amount_range"] == {"low": "-49.49", "high": "-49.49"}
        assert Decimal(card["draft"]["amount"]) == Decimal("-49.49")
        # The listed occurrences are the same per-day totals, the latest 12.
        listed = card["evidence"]["occurrences"]
        assert len(listed) == service.EVIDENCE_OCCURRENCES_CAP
        assert {Decimal(o["amount"]) for o in listed} == {Decimal("-49.49")}
        assert listed[-1]["date"] == summary["last"]

    def test_a_month_end_bill_is_drafted_on_the_last_day(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import clock

        # The last day of each of the last six months, seen from today.
        ends: list[date] = []
        first_of_month = clock.ledger_today().replace(day=1)
        for _ in range(6):
            first_of_month = (first_of_month - timedelta(days=1)).replace(day=1)
            ends.append(
                (first_of_month.replace(day=28) + timedelta(days=4)).replace(day=1)
                - timedelta(days=1)
            )
        for on in ends:
            _one_sided(
                migrated_engine,
                account_path="assets.checking",
                amount="-75.00",
                on=on,
                payee="Example Rent",
            )
        _detect(client)
        card = _schedule_card(client, "Example Rent")
        assert card["draft"]["rrule"] == "FREQ=MONTHLY;BYMONTHDAY=-1"

    def test_a_dividend_a_same_day_trade_spends_is_not_income(self, db_session: Session) -> None:
        from purser import ledger, schedules
        from purser.core import ledger as core
        from purser.feed import importer

        broker = ledger.create_account(
            db_session,
            name="Broker",
            type_="brokerage",
            path="assets.broker",
            actor_token_id=None,
        )
        income = importer._uncategorized(db_session, income=True)
        securities = ledger.securities_account(db_session)

        def row(amount: str, on: date, payee: str, category_id: object, system: bool) -> None:
            ledger.create_flat_transaction(
                db_session,
                account_ref=str(broker.id),
                category_ref=str(category_id),
                amount=Decimal(amount),
                date=on,
                payee_name=payee,
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=f"h-{payee}-{on}-{amount}",
                system_leg=system,
            )

        for months_ago in range(5, -1, -1):
            on = _month_day(months_ago, 15)
            # Reinvested: the dividend and the buy that spends it, same day.
            row("31.17", on, "Example Fund Dividend", income.id, False)
            row("-31.17", on, "Example Fund Reinvest", securities.id, True)
            # Paid out: interest that stays as cash.
            row("12.00", _month_day(months_ago, 1), "Example Interest", income.id, False)
        found = schedules.detect_schedules(db_session, actor_token_id=None)
        payees = {s.draft["payee"] for s in found if s.subject_account_id == broker.id}
        assert payees == {"Example Interest"}
        (interest,) = [s for s in found if s.subject_account_id == broker.id]
        assert "investment account" in (interest.evidence or {})["warning"]


def test_a_schedule_card_written_before_1189_keeps_its_summary(
    seeded: None, client: TestClient, migrated_engine: Engine, db_session: Session
) -> None:
    """Evidence stored before #1189 carries no ``count``/``first``/``last``:
    its summary still describes its occurrences, open or decided, instead of
    reading "no history" (#1189 review)."""
    import uuid

    _seed_recurring(migrated_engine, "Example Stream")
    sid = _detect(client)["suggestions"][0]["suggestion_id"]
    row = db_session.get(Suggestion, uuid.UUID(sid))
    assert row is not None
    old = dict(row.evidence or {})
    for key in ("count", "first", "last"):
        old.pop(key)
    old["amount"] = {k: v for k, v in old["amount"].items() if not k.startswith("earlier")}
    row.evidence = old
    db_session.commit()
    summary = client.get(f"/suggestions/{sid}").json()["evidence_summary"]
    assert summary["count"] == 3
    assert summary["first"] == _month_day(2, 15).isoformat()
    assert summary["last"] == _month_day(0, 15).isoformat()
    assert summary["amount_range"] == {"low": "-15.99", "high": "-15.99"}
