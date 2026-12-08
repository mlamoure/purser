"""Dismiss every card of a Recommendations type at once (#1192, decision 235).

On Needs attention's two Recommendations types that hold suggestion cards
(Recommended scheduled transactions, Category rules), one decision rejects
every open card of the type: the same durable decision as rejecting each
card (scope exact, remembered, one audit row and one event per card), after
a confirmation of the count the caller read. Snoozed cards are left alone;
the Problems and To decide types are refused, and Other uncategorized
transactions keeps its own snooze and never. REST (`POST /attention/dismiss`)
and MCP (`dismiss_recommendation`) take the same call.

Synthetic data only; dates come from the pinned clock (#533).
"""

import json
import re
import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

import purser.db
from purser import attention, crypto
from purser import suggestions as service
from tests.conftest import today
from tests.test_mcp import LiveServer, _mcp_call, live_server  # noqa: F401 (fixture re-export)

CHECKING = "assets.checking"
SAVINGS = "assets.savings"
BROKER = "assets.broker"


@pytest.fixture
def seeded(admin_client: TestClient) -> TestClient:
    for name, type_, path in (
        ("Everyday", "checking", CHECKING),
        ("Reserve", "savings", SAVINGS),
        ("Broker", "brokerage", BROKER),
    ):
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    return admin_client


def _account_id(session: Session, path: str) -> uuid.UUID:
    from purser import ledger

    return ledger.resolve_account(session, path).id


def _schedule_card(session: Session, n: int, *, account: str = CHECKING) -> service.Suggestion:
    draft = service.ScheduleDraft(
        name=f"Example Service {n}",
        account=account,
        rrule="FREQ=MONTHLY;BYMONTHDAY=3",
        dtstart=today() + timedelta(days=3),
        amount=f"-{n + 10}.00",  # type: ignore[arg-type]
        payee=f"Example Service {n}",
    )
    return service._create(
        session,
        kind=service.KIND_SCHEDULE,
        draft=draft.stored(),
        source="agent",
        fingerprint=f"test-schedule:{uuid.uuid4()}",
        subject_account_id=_account_id(session, account),
        subject_payee_id=None,
        counterparty_account_id=None,
        evidence=None,
        confidence=None,
        detector="agent",
        detector_version=1,
        actor_token_id=None,
        event_payload={"name": draft.name, "account": account},
    )


def _rule_card(session: Session, n: int) -> service.Suggestion:
    account_id = _account_id(session, BROKER)
    draft = service.TradeRuleDraft(
        account=BROKER, account_id=account_id, match_text=f"EXAMPLE BROKER BUY {n}"
    )
    return service._create(
        session,
        kind=service.KIND_TRADE_RULE,
        draft=draft.stored(),
        source=service.SOURCE_MARK,
        fingerprint=f"test-trade-rule:{uuid.uuid4()}",
        subject_account_id=account_id,
        subject_payee_id=None,
        counterparty_account_id=None,
        evidence=None,
        confidence=None,
        detector=service.TRADE_RULE_DETECTOR,
        detector_version=1,
        actor_token_id=None,
        event_payload={},
    )


def _cards(schedules: int = 0, rules: int = 0, *, account: str = CHECKING) -> list[str]:
    with purser.db.get_sessionmaker()() as session:
        rows = [_schedule_card(session, n, account=account) for n in range(schedules)]
        rows += [_rule_card(session, n) for n in range(rules)]
        session.commit()
        return [str(r.id) for r in rows]


def _snooze(card: str) -> None:
    with purser.db.get_sessionmaker()() as session:
        row = session.get(service.Suggestion, uuid.UUID(card))
        assert row is not None
        row.snooze_until = today() + timedelta(days=10)
        session.commit()


def _status(engine: Engine, card: str) -> tuple[str, str | None, bool]:
    with engine.connect() as conn:
        status, scope, decided_by = conn.execute(
            text("SELECT status, reject_scope, decided_by FROM suggestions WHERE id = :id"),
            {"id": card},
        ).one()
    return status, scope, decided_by is not None


def _type_count(client: TestClient, key: str, **params: str) -> int:
    resp = client.get("/attention/summary", params=params)
    assert resp.status_code == 200, resp.text
    return int(next(t for t in resp.json()["types"] if t["key"] == key)["count"])


def _dismiss(client: TestClient, **body: Any) -> Any:
    return client.post("/attention/dismiss", json={"decision": "reject", **body})


def _audits(engine: Engine, action: str) -> list[tuple[str, dict[str, Any]]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT entity_id, before_after_enc FROM audit_log"
                " WHERE action = :a AND kind = 'change' ORDER BY at"
            ),
            {"a": action},
        ).all()
    return [(str(r[0]), json.loads(crypto.decrypt(bytes(r[1])))) for r in rows]


def _decided_events(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return [
            str(r)
            for r in conn.execute(
                text("SELECT entity_id FROM events WHERE type = 'suggestion.decided'")
            ).scalars()
        ]


def test_the_two_recommendation_types_of_cards_take_it_and_nothing_else() -> None:
    """Derived from the table: a recommended type that holds suggestion
    kinds. Every kind they hold rejects plainly (no kind-specific branch in
    decide), which is what lets one statement reject them all."""
    assert [t.key for t in attention.TYPES if attention.dismisses_all(t.key)] == [
        "recommended_schedules",
        "category_rules",
    ]
    for t in attention.TYPES:
        if attention.dismisses_all(t.key):
            assert set(t.kinds) <= service.PLAIN_REJECT_KINDS


def test_dismiss_all_rejects_every_open_card_of_the_type_for_good(
    seeded: TestClient, migrated_engine: Engine
) -> None:
    schedules = _cards(schedules=3)
    snoozed = _cards(schedules=1)[0]
    _snooze(snoozed)
    rules = _cards(rules=2)
    assert _type_count(seeded, "recommended_schedules") == 3
    assert _type_count(seeded, "category_rules") == 2

    resp = _dismiss(seeded, kind="recommended_schedules", confirm_count=3)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"kind": "recommended_schedules", "dismissed": 3}

    # The type is empty; the other type and the snoozed card are untouched.
    assert _type_count(seeded, "recommended_schedules") == 0
    assert _type_count(seeded, "category_rules") == 2
    for card in schedules:
        assert _status(migrated_engine, card) == ("rejected", "exact", True)
    assert _status(migrated_engine, snoozed)[0] == "open"
    for card in rules:
        assert _status(migrated_engine, card)[0] == "open"

    # The same decision as rejecting each card: one audit row and one event
    # per card, in the words decide_suggestion records.
    audits = _audits(migrated_engine, "suggestion.decide")
    assert sorted(entity for entity, _ in audits) == sorted(schedules)
    for _, change in audits:
        assert change["before"] == {"status": "open", "snooze_until": None}
        assert change["after"] == {
            "decision": "reject",
            "status": "rejected",
            "reject_scope": "exact",
            "snooze_until": None,
            "result_entity_id": None,
        }
    assert sorted(_decided_events(migrated_engine)) == sorted(schedules)

    # Remembered: detection never files these patterns again, and nothing
    # takes the decision back (a single reject has no undo either).
    with purser.db.get_sessionmaker()() as session:
        for card in schedules:
            row = session.get(service.Suggestion, uuid.UUID(card))
            assert row is not None
            assert service.is_suppressed(
                session,
                fingerprint=row.fingerprint,
                account_id=row.subject_account_id,
                counterparty_account_id=None,
                payee_id=None,
            )
    undo = seeded.post(f"/suggestions/{schedules[0]}/undo")
    assert undo.status_code == 422

    # Category rules too.
    resp = _dismiss(seeded, kind="category_rules", confirm_count=2)
    assert resp.json() == {"kind": "category_rules", "dismissed": 2}
    assert _type_count(seeded, "category_rules") == 0


def test_the_count_read_must_be_confirmed(seeded: TestClient, migrated_engine: Engine) -> None:
    """A card filed between the read and the call is never dismissed unseen:
    a count that differs is refused with the current one, and nothing is
    decided."""
    cards = _cards(schedules=2)
    missing = seeded.post(
        "/attention/dismiss", json={"kind": "recommended_schedules", "decision": "reject"}
    )
    assert missing.status_code == 422
    assert "confirm_count=2" in missing.text
    _cards(schedules=1)  # filed after the person read 2
    stale = _dismiss(seeded, kind="recommended_schedules", confirm_count=2)
    assert stale.status_code == 422
    assert "3 open" in stale.text and "confirm_count=3" in stale.text
    for card in cards:
        assert _status(migrated_engine, card)[0] == "open"
    assert _audits(migrated_engine, "suggestion.decide") == []
    assert _dismiss(seeded, kind="recommended_schedules", confirm_count=3).json()["dismissed"] == 3


def test_an_account_narrows_it_as_the_pages_filter_does(
    seeded: TestClient, migrated_engine: Engine
) -> None:
    on_checking = _cards(schedules=2)
    on_savings = _cards(schedules=1, account=SAVINGS)
    assert _type_count(seeded, "recommended_schedules", account=SAVINGS) == 1
    resp = _dismiss(seeded, kind="recommended_schedules", confirm_count=1, account=SAVINGS)
    assert resp.json() == {"kind": "recommended_schedules", "dismissed": 1}
    assert _status(migrated_engine, on_savings[0])[0] == "rejected"
    for card in on_checking:
        assert _status(migrated_engine, card)[0] == "open"
    assert (
        _dismiss(
            seeded, kind="recommended_schedules", confirm_count=2, account="nowhere"
        ).status_code
        == 404
    )


def test_only_recommendations_of_cards_are_dismissed_and_it_takes_write_scope(
    seeded: TestClient,
) -> None:
    _cards(schedules=1)
    for body in (
        # Problems and To decide wait for a decision: never offered.
        {"kind": "late_bills", "decision": "reject", "confirm_count": 0},
        {"kind": "possible_transfers", "decision": "reject", "confirm_count": 0},
        {"kind": "uncategorized", "decision": "reject", "confirm_count": 0},
        # Other uncategorized transactions keeps its own snooze and never.
        {"kind": "uncategorized_other", "decision": "reject", "confirm_count": 0},
        # A type of cards is rejected, not snoozed or hidden.
        {"kind": "recommended_schedules", "decision": "snooze"},
        {"kind": "recommended_schedules", "decision": "never", "confirm_count": 1},
    ):
        assert seeded.post("/attention/dismiss", json=body).status_code == 422, body
    reader = seeded.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()["token"]
    denied = seeded.post(
        "/attention/dismiss",
        json={"kind": "recommended_schedules", "decision": "reject", "confirm_count": 1},
        headers={"Authorization": f"Bearer {reader}"},
    )
    assert denied.status_code == 403
    assert _type_count(seeded, "recommended_schedules") == 1


def test_a_few_hundred_cards_are_dismissed_in_one_call(
    seeded: TestClient, migrated_engine: Engine
) -> None:
    """After an import of years of history a type can hold hundreds of
    cards: one call rejects them all, in one transaction."""
    cards = _cards(schedules=300)
    resp = _dismiss(seeded, kind="recommended_schedules", confirm_count=300)
    assert resp.json() == {"kind": "recommended_schedules", "dismissed": 300}
    with migrated_engine.connect() as conn:
        statuses = conn.execute(
            text("SELECT status, count(*) FROM suggestions WHERE id = ANY(:ids) GROUP BY status"),
            {"ids": [uuid.UUID(c) for c in cards]},
        ).all()
    assert [tuple(r) for r in statuses] == [("rejected", 300)]
    assert len(_audits(migrated_engine, "suggestion.decide")) == 300
    assert _type_count(seeded, "recommended_schedules") == 0


def test_an_agent_dismisses_a_type_with_the_count_it_read(
    seeded: TestClient,
    live_server: LiveServer,  # noqa: F811
    migrated_engine: Engine,
) -> None:
    rules = _cards(rules=2)
    agent = seeded.post("/tokens", json={"name": "my-agent", "scopes": ["read", "write"]})
    token = agent.json()["token"]
    (picture,) = _mcp_call(
        live_server.url, token, [("needs_attention", {"kind": "category_rules"})]
    )
    (group,) = picture["groups"]
    assert group["count"] == 2
    stale, missing, other, done = _mcp_call(
        live_server.url,
        token,
        [
            (
                "dismiss_recommendation",
                {"kind": "category_rules", "decision": "reject", "confirm_count": 1},
            ),
            ("dismiss_recommendation", {"kind": "category_rules", "decision": "reject"}),
            (
                "dismiss_recommendation",
                {"kind": "payment_variations", "decision": "reject", "confirm_count": 0},
            ),
            (
                "dismiss_recommendation",
                {"kind": "category_rules", "decision": "reject", "confirm_count": 2},
            ),
        ],
    )
    assert "confirm_count=2" in stale["error"]
    assert "confirm_count=2" in missing["error"]
    assert "Recommendations" in other["error"]
    assert done == {"kind": "category_rules", "dismissed": 2}
    for card in rules:
        assert _status(migrated_engine, card) == ("rejected", "exact", True)


def test_the_tool_says_it_takes_the_count_and_rejects_for_good() -> None:
    from purser.mcp.tools_attention import dismiss_recommendation

    doc = " ".join((dismiss_recommendation.__doc__ or "").split())
    assert "confirm_count" in doc
    assert "recommended_schedules" in doc and "category_rules" in doc
    assert "no undo" in doc
    # The MCP gateway drops a tool whose description holds on<word>=.
    assert not re.search(r"\bon\w*=", doc)
