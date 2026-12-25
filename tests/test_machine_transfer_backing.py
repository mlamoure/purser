"""A scheduled card payment and machine transfer answers on fed accounts (#1247)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from purser import ai_providers, config, digest, ledger, matching, transfers
from purser.core import ledger as core_ledger
from purser.db import get_sessionmaker
from purser.feed import importer, reconcile
from purser.models import Account, Transaction
from tests.conftest import PinnedClock, today
from tests.revision_rows import live_revision_id
from tests.test_categorize import _ai_env, _mock_ai_transport
from tests.test_feed import _recent_epoch
from tests.test_schedule_transfer_signal import (
    _confirmed_events_for,
    _june_instance,
    _matches,
    _nightly,
    _transfer_schedule,
)
from tests.test_transfer_pair_suggestions import _categorize_rule
from tests.test_transfers import SETUP_TOKEN, Harness, RealHttpxClient, _epoch

CHECKING = "assets.checking"
CARD_A = "liabilities.card_a"
CARD_B = "liabilities.card_b"
OUT = {
    "id": "checking-payment",
    "posted": _epoch(20),
    "amount": "-1200.00",
    "description": "EXAMPLE AUTOPAY",
}
CREDIT = {
    "id": "card-payment",
    "posted": _epoch(20),
    "amount": "1200.00",
    "description": "EXAMPLE AUTOPAY",
}


def _payload(
    *,
    outgoing: list[dict[str, Any]] | None = None,
    incoming: list[dict[str, Any]] | None = None,
    other: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "errors": [],
        "accounts": [
            {
                "id": path,
                "name": name,
                "currency": "USD",
                "org": {"name": "Example Financial"},
                "balance": sum(
                    (Decimal(row["amount"]) for row in rows), Decimal(0)
                ).to_eng_string(),
                "transactions": rows,
            }
            for path, name, rows in [
                (CHECKING, "Example Checking", outgoing or []),
                (CARD_A, "Example Card A", incoming or []),
                (CARD_B, "Example Card B", other or []),
            ]
        ],
    }


@pytest.fixture
def card_feed(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> tuple[Harness, str]:
    harness = Harness(client, monkeypatch)
    harness.use_payload(_payload())
    response = client.post("/connections", json={"setup_token": SETUP_TOKEN})
    assert response.status_code == 201, response.text
    connection_id = response.json()["id"]
    harness.sync(connection_id)
    for path in (CHECKING, CARD_A, CARD_B):
        response = client.post(
            f"/connections/{connection_id}/map",
            json={
                "external_id": path,
                "create": {
                    "name": path.rsplit(".", 1)[1],
                    "type": "checking" if path == CHECKING else "credit_card",
                    "path": path,
                },
            },
        )
        assert response.status_code == 200, response.text
    return harness, connection_id


def _rows(client: TestClient, account: str) -> list[dict[str, Any]]:
    response = client.get("/transactions", params={"account": account})
    assert response.status_code == 200, response.text
    return response.json()["items"]


def _schedule_card_payment(
    client: TestClient, name: str = "Example card payment", **extra: Any
) -> str:
    values = {"amount": "-1200.00", "counterparty_account": CARD_A, **extra}
    return _june_instance(_transfer_schedule(client, name=name, **values))


def _recommendation_to_transfer(client: TestClient) -> str:
    (pair,) = client.get("/matching/transfer-candidates").json()
    response = client.post(
        "/matching/confirm-transfer",
        json={"outgoing_id": pair["outgoing_id"], "incoming_id": pair["incoming_id"]},
    )
    assert response.status_code == 200, response.text
    return response.json()["merged_transaction_id"]


@pytest.mark.parametrize("mode", ["when_certain", "recommend"])
@pytest.mark.parametrize("first", ["card", "checking", "pending", "misleading", "estimate"])
def test_scheduled_payment_settles_on_its_first_fitting_bank_row(
    card_feed: tuple[Harness, str],
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    mode: str,
    first: str,
) -> None:
    """Decision 422 (amending 244): under When certain the first posted
    bank row that meets the schedule's criteria settles it, from either
    account, and is held for the other bank's row. A bank-pending row, a row
    whose text does not name the transfer and a row under Recommend wait as
    a proposal. An AI answer never names the funding account in either
    case."""
    settles = mode == "when_certain" and first in ("card", "checking")
    harness, connection_id = card_feed
    assert client.put("/config", json={"auto_match": mode}).status_code == 200
    estimate = {"amount_type": "estimated", "amount_match": "any"} if first == "estimate" else {}
    expected_id = _schedule_card_payment(client, **estimate)
    debit, credit = OUT, CREDIT
    if first in ("misleading", "estimate"):
        debit = {**OUT, "description": "EXAMPLE ONLINE ENTRY"}
        credit = {
            **CREDIT,
            "description": "EXAMPLE CARD B" if first == "misleading" else "EXAMPLE WEB CREDIT",
        }
    if first == "checking":
        debit = {**OUT, "description": "EXAMPLE AUTOPAY CARD_A"}
        harness.use_payload(_payload(outgoing=[debit]))
        bank, absent = CHECKING, CARD_A
    else:
        initial = {**credit, "pending": True} if first == "pending" else credit
        harness.use_payload(_payload(incoming=[initial]))
        bank, absent = CARD_A, CHECKING
    harness.sync(connection_id)
    matches = _matches(migrated_engine, expected_id)
    assert [state for _, state, _ in matches] == ["confirmed" if settles else "proposed"]
    assert _confirmed_events_for(migrated_engine, expected_id) == int(settles)
    with get_sessionmaker()() as session:
        upcoming = digest._upcoming(session, date(2026, 6, 19))["items"]
        assert any(item["transaction_id"] == expected_id for item in upcoming) == (
            bank == CARD_A and not settles
        )
        for path in (CHECKING, CARD_A):
            account = session.query(Account).filter_by(path=path).one()
            excluded = matching.proposed_settlements(
                session, account_id=account.id, expected_ids=[UUID(expected_id)]
            )
            assert (UUID(expected_id) in excluded) == (bank == path and not settles)

    asked = []

    def wrong_answer(*args: Any, **kwargs: Any) -> ai_providers.Suggestion:
        asked.append(kwargs["description"])
        return ai_providers.Suggestion("transfer", 0.99, "test-model")

    with monkeypatch.context() as ai:
        _ai_env(ai, "openai")
        ai.setattr(ai_providers, "suggest", wrong_answer)
        response = client.post("/categorize/run")
    config.get_settings.cache_clear()
    assert response.status_code == 200, response.text
    assert asked == []
    assert not _rows(client, absent) and not _rows(client, CARD_B)
    assert len(_rows(client, bank)) == 1

    if first == "pending":
        harness.use_payload(_payload(incoming=[credit]))
        harness.sync(connection_id)
        (row,) = _rows(client, CARD_A)
        assert row["status"] == "posted"
        # Posted, it settles the payment on its own under When certain.
        assert _confirmed_events_for(migrated_engine, expected_id) == int(mode == "when_certain")

    harness.use_payload(_payload(outgoing=[debit], incoming=[credit]))
    harness.sync(connection_id)
    if mode == "recommend":
        assert not _rows(client, CHECKING)[0]["is_transfer"]
        _recommendation_to_transfer(client)
        _nightly()
        (proposal,) = [m for m in _matches(migrated_engine, expected_id) if m[1] == "proposed"]
        response = client.post(f"/matching/{proposal[0]}/confirm")
        assert response.status_code == 200, response.text

    for _ in range(3):
        harness.sync(connection_id)
    (checking,) = _rows(client, CHECKING)
    (card,) = _rows(client, CARD_A)
    assert checking["is_transfer"] and checking["id"] == card["id"]
    assert not _rows(client, CARD_B)
    assert _confirmed_events_for(migrated_engine, expected_id) == 1
    accounts = client.get("/accounts", params={"include_balances": True}).json()
    assert {
        a["path"]: Decimal(a["balance"])
        for a in accounts
        if a["path"] in (CHECKING, CARD_A, CARD_B)
    } == {
        CHECKING: Decimal("-1200.00"),
        CARD_A: Decimal("1200.00"),
        CARD_B: Decimal("0"),
    }
    with migrated_engine.connect() as conn:
        [(balance, legs)] = conn.execute(
            text("SELECT sum(amount), count(*) FROM postings WHERE transaction_id = :id"),
            {"id": checking["id"]},
        )
    assert balance == Decimal(0) and legs == 2


@pytest.mark.parametrize("mode", ["when_certain", "recommend"])
def test_waiting_rule_answer_identifies_opaque_rows_when_both_arrive(
    card_feed: tuple[Harness, str],
    client: TestClient,
    mode: str,
) -> None:
    harness, connection_id = card_feed
    assert client.put("/config", json={"auto_match": mode}).status_code == 200
    _categorize_rule(client, "web debit", f"[{CARD_A}]")
    debit = {**OUT, "description": "WEB DEBIT"}
    credit = {**CREDIT, "description": "ONLINE CREDIT"}
    harness.use_payload(_payload(outgoing=[debit]))
    harness.sync(connection_id)
    assert not _rows(client, CARD_A)
    assert not _rows(client, CHECKING)[0]["is_transfer"]

    harness.use_payload(_payload(outgoing=[debit], incoming=[credit]))
    harness.sync(connection_id)
    if mode == "recommend":
        assert not _rows(client, CHECKING)[0]["is_transfer"]
        _recommendation_to_transfer(client)
    assert _rows(client, CHECKING)[0]["is_transfer"]
    assert _rows(client, CHECKING)[0]["id"] == _rows(client, CARD_A)[0]["id"]


@pytest.mark.parametrize("mode", ["when_certain", "recommend"])
def test_account_answer_never_eliminates_a_second_bank_candidate(
    card_feed: tuple[Harness, str],
    client: TestClient,
    mode: str,
) -> None:
    harness, connection_id = card_feed
    assert client.put("/config", json={"auto_match": mode}).status_code == 200
    _categorize_rule(client, "example autopay", f"[{CARD_A}]")
    harness.use_payload(_payload(outgoing=[OUT], incoming=[CREDIT], other=[CREDIT]))
    harness.sync(connection_id)
    assert not _rows(client, CHECKING)[0]["is_transfer"]
    assert len(client.get("/matching/transfer-candidates").json()) == 2


@pytest.mark.parametrize("mode", ["when_certain", "recommend"])
@pytest.mark.parametrize("actor", ["unfed_rule", "person"])
def test_an_unfed_target_or_a_person_can_record_the_other_side(
    card_feed: tuple[Harness, str],
    client: TestClient,
    mode: str,
    actor: str,
) -> None:
    harness, connection_id = card_feed
    assert client.put("/config", json={"auto_match": mode}).status_code == 200
    if actor == "unfed_rule":
        target = "liabilities.offline"
        response = client.post(
            "/accounts", json={"path": target, "name": "Offline Card", "type": "credit_card"}
        )
        assert response.status_code == 201, response.text
        _categorize_rule(client, "example autopay", f"[{target}]")
    else:
        target = CARD_A
    harness.use_payload(_payload(outgoing=[OUT]))
    harness.sync(connection_id)
    (row,) = _rows(client, CHECKING)
    if actor == "person":
        response = client.patch(f"/transactions/{row['id']}", json={"category": f"[{target}]"})
        assert response.status_code == 200, response.text
    (transfer,) = _rows(client, target)
    assert transfer["is_transfer"] and Decimal(transfer["amount"]) == Decimal("1200.00")
    with get_sessionmaker()() as session:
        tx = session.get_one(Transaction, UUID(live_revision_id(transfer["id"])))
        backed = transfers.posted_backed_sides(session, tx)
        assert (
            len(backed) == 1
            and next(p.account_id for p in tx.postings if p.account.path == target) not in backed
        )


@pytest.mark.parametrize("mode", ["when_certain", "recommend"])
def test_competing_payment_schedules_are_offered_for_review(
    card_feed: tuple[Harness, str], client: TestClient, migrated_engine: Engine, mode: str
) -> None:
    harness, connection_id = card_feed
    assert client.put("/config", json={"auto_match": mode}).status_code == 200
    expected = {
        _schedule_card_payment(client, "Example card payment"),
        _schedule_card_payment(client, "Example card repayment"),
    }
    harness.use_payload(_payload(incoming=[CREDIT]))
    harness.sync(connection_id)

    def proposal() -> dict[str, Any]:
        response = client.get("/suggestions", params={"kind": "match", "status": "open"})
        assert response.status_code == 200, response.text
        (card,) = response.json()
        return card

    first = proposal()
    assert first["draft"]["expected_id"] in expected
    assert first["draft"]["reason"] == "ambiguous"
    rejected = client.post(
        f"/suggestions/{first['id']}/decide", json={"decision": "reject", "reject_scope": "exact"}
    )
    assert rejected.status_code == 200, rejected.text
    _nightly()
    # The rejected schedule no longer competes (#1609), so the row is the
    # other one's alone: matched, or proposed when Purser only recommends.
    (other,) = expected - {first["draft"]["expected_id"]}
    assert _confirmed_events_for(migrated_engine, first["draft"]["expected_id"]) == 0
    if mode == "when_certain":
        assert _confirmed_events_for(migrated_engine, other) == 1
    else:
        assert proposal()["draft"]["expected_id"] == other
        assert _confirmed_events_for(migrated_engine, other) == 0


@pytest.mark.parametrize("mode", ["when_certain", "recommend"])
def test_rejected_transfer_pair_is_still_rejected(
    card_feed: tuple[Harness, str], client: TestClient, mode: str
) -> None:
    harness, connection_id = card_feed
    assert client.put("/config", json={"auto_match": mode}).status_code == 200
    debit = {**OUT, "description": "WEB DEBIT"}
    credit = {**CREDIT, "description": "ONLINE CREDIT"}
    harness.use_payload(_payload(outgoing=[debit], incoming=[credit]))
    harness.sync(connection_id)
    (pair,) = client.get("/matching/transfer-candidates").json()
    response = client.post(
        "/matching/transfer-candidates/reject",
        json={"outgoing_id": pair["outgoing_id"], "incoming_id": pair["incoming_id"]},
    )
    assert response.status_code == 200, response.text
    _categorize_rule(client, "web debit", f"[{CARD_A}]")
    harness.sync(connection_id)
    assert not _rows(client, CHECKING)[0]["is_transfer"]
    assert client.get("/matching/transfer-candidates").json() == []


def test_explicit_transfer_keeps_its_posting_but_settles_after_pending_receipt_posts(
    card_feed: tuple[Harness, str], client: TestClient, migrated_engine: Engine
) -> None:
    harness, connection_id = card_feed
    # The explicit transfer is the person's statement, whether the other
    # bank has sent its copy or the schedule has been created yet.
    harness.use_payload(_payload(incoming=[CREDIT]))
    harness.sync(connection_id)
    (row,) = _rows(client, CARD_A)
    response = client.patch(f"/transactions/{row['id']}", json={"category": f"[{CHECKING}]"})
    assert response.status_code == 200, response.text
    (transfer,) = _rows(client, CARD_A)
    pending = {**OUT, "pending": True}
    harness.use_payload(_payload(outgoing=[pending], incoming=[CREDIT]))
    harness.sync(connection_id)
    (debit,) = [item for item in _rows(client, CHECKING) if not item["is_transfer"]]
    response = client.post(
        "/matching/confirm-transfer",
        json={"outgoing_id": debit["id"], "incoming_id": transfer["id"]},
    )
    assert response.status_code == 200, response.text
    expected_id = _schedule_card_payment(client)
    _nightly()
    assert _confirmed_events_for(migrated_engine, expected_id) == 0
    assert _rows(client, CHECKING)[0]["id"] == transfer["id"]

    harness.use_payload(_payload(outgoing=[OUT], incoming=[CREDIT]))
    harness.sync(connection_id)
    assert _confirmed_events_for(migrated_engine, expected_id) == 1


def test_automatic_merge_respects_a_schedule_hold_written_after_selection(
    card_feed: tuple[Harness, str], client: TestClient, migrated_engine: Engine
) -> None:
    harness, connection_id = card_feed
    harness.use_payload(
        _payload(
            outgoing=[{**OUT, "description": "WEB DEBIT"}],
            incoming=[{**CREDIT, "description": "ONLINE CREDIT"}],
        )
    )
    harness.sync(connection_id)
    (checking,) = _rows(client, CHECKING)
    (credit,) = _rows(client, CARD_A)
    expected_id = _schedule_card_payment(client, account=CARD_B)

    with get_sessionmaker()() as selected, get_sessionmaker()() as writer:
        outgoing = matching._load_tx(selected, UUID(checking["id"]))
        incoming = matching._load_tx(selected, UUID(credit["id"]))
        assert not matching.scheduled_transfer_holds(selected, only=[incoming.id])
        matching.propose_pair(
            writer,
            expected=matching._load_tx(writer, UUID(expected_id)),
            posted=matching._load_tx(writer, incoming.id),
            reason="ambiguous",
            actor_token_id=None,
            via="test",
        )
        writer.commit()
        with pytest.raises(ledger.RowChanged, match="changed after selection"):
            matching._confirm_transfer_pair(
                selected,
                outgoing=outgoing,
                incoming=incoming,
                token=None,
                skip_busy=True,
                recheck_selection=True,
            )
    assert [state for _, state, _ in _matches(migrated_engine, expected_id)] == ["proposed"]
    assert not _rows(client, CHECKING)[0]["is_transfer"]
    assert not _rows(client, CARD_A)[0]["is_transfer"]


def test_conflicting_categorize_answers_remain_separate(
    card_feed: tuple[Harness, str], client: TestClient
) -> None:
    harness, connection_id = card_feed
    assert client.put("/config", json={"auto_match": "when_certain"}).status_code == 200
    _categorize_rule(client, "web debit", f"[{CARD_B}]")
    _categorize_rule(client, "online credit", f"[{CHECKING}]")
    harness.use_payload(
        _payload(
            outgoing=[{**OUT, "description": "WEB DEBIT"}],
            incoming=[{**CREDIT, "description": "ONLINE CREDIT"}],
        )
    )
    harness.sync(connection_id)
    assert not _rows(client, CHECKING)[0]["is_transfer"]
    response = client.post("/categorize/run")
    assert response.status_code == 200, response.text
    assert not _rows(client, CHECKING)[0]["is_transfer"]


def test_automatic_absorb_rechecks_intervening_schedule_hold(
    card_feed: tuple[Harness, str], client: TestClient
) -> None:
    harness, connection_id = card_feed
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    harness.use_payload(_payload(incoming=[CREDIT]))
    harness.sync(connection_id)
    (credit,) = _rows(client, CARD_A)
    response = client.patch(f"/transactions/{credit['id']}", json={"category": f"[{CHECKING}]"})
    assert response.status_code == 200, response.text
    harness.use_payload(_payload(outgoing=[OUT], incoming=[CREDIT]))
    harness.sync(connection_id)
    (debit,) = [item for item in _rows(client, CHECKING) if not item["is_transfer"]]
    expected_id = _schedule_card_payment(client, counterparty_account=CARD_B)
    debit_id = UUID(debit["id"])
    with get_sessionmaker()() as selected, get_sessionmaker()() as writer:
        plan = transfers.plan_auto_links(selected, [])
        assert len(plan.absorbs) == 1
        assert plan.absorbs[0].row.id == debit_id
        matching.propose_pair(
            writer,
            expected=matching._load_tx(writer, UUID(expected_id)),
            posted=matching._load_tx(writer, debit_id),
            reason="ambiguous",
            actor_token_id=None,
            via="test",
        )
        writer.commit()
        stats = transfers.execute_link_plan(selected, plan)
        assert stats["transfers_absorbed"] == 0


def test_later_schedule_conflict_surfaces_the_existing_hold(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    pinned_clock: PinnedClock,
    migrated_engine: Engine,
) -> None:
    pinned_clock.set(datetime(2026, 6, 20, 16, tzinfo=UTC))
    harness, connection_id = card_feed.__wrapped__(clean_db, client, monkeypatch)
    assert client.put("/config", json={"auto_match": "when_certain"}).status_code == 200

    def make_schedule(name: str) -> str:
        schedule_id = UUID(
            _transfer_schedule(
                client,
                name=name,
                amount="-1200.00",
                counterparty_account=CARD_A,
            )
        )
        with get_sessionmaker()() as session:
            return str(
                session.scalars(
                    select(Transaction.id).where(
                        Transaction.schedule_id == schedule_id,
                        Transaction.date == date(2026, 6, 20),
                    )
                ).one()
            )

    first = make_schedule("First example payment")
    # Bank-pending, so it is held through a proposal (decision 422): a
    # posted row would settle the only schedule there is.
    harness.use_payload(_payload(incoming=[{**CREDIT, "pending": True}]))
    harness.sync(connection_id)
    assert [state for _, state, _ in _matches(migrated_engine, first)] == ["proposed"]
    query = {"kind": "match", "status": "open"}
    assert client.get("/suggestions", params=query).json() == []
    second = make_schedule("Second example payment")
    assert second != first
    _nightly()
    response = client.get("/suggestions", params=query)
    assert response.status_code == 200, response.text
    assert [card["draft"]["reason"] for card in response.json()] == ["ambiguous"]


@pytest.mark.parametrize("prune", [False, True])
def test_aged_machine_pending_does_not_post_after_mapping(
    card_feed: tuple[Harness, str],
    client: TestClient,
    migrated_engine: Engine,
    prune: bool,
) -> None:
    harness, connection_id = card_feed
    assert client.put("/config", json={"auto_match": "when_certain"}).status_code == 200
    target = "liabilities.extra"
    response = client.post(
        "/accounts", json={"name": "Extra Example Card", "path": target, "type": "credit_card"}
    )
    assert response.status_code == 201, response.text
    account_id = response.json()["id"]
    _categorize_rule(client, "web debit", f"[{target}]")
    pending = {**OUT, "description": "WEB DEBIT", "pending": True}
    harness.use_payload(_payload(outgoing=[pending]))
    harness.sync(connection_id)
    (pending_transfer,) = _rows(client, target)
    assert pending_transfer["status"] == "pending" and pending_transfer["is_transfer"]

    def feed(outgoing: list[dict[str, Any]]) -> dict[str, Any]:
        payload = _payload(outgoing=outgoing)
        payload["accounts"].append(
            {
                "id": "extra",
                "name": "Extra Example Card",
                "currency": "USD",
                "balance": "0.00",
                "transactions": [],
            }
        )
        return payload

    harness.use_payload(feed([pending]))
    harness.sync(connection_id)
    response = client.post(
        f"/connections/{connection_id}/map", json={"external_id": "extra", "account_id": account_id}
    )
    assert response.status_code == 200, response.text
    if prune:
        with migrated_engine.begin() as connection:
            result = connection.execute(
                text(
                    "DELETE FROM audit_log WHERE action = 'transaction.categorize'"
                    " AND entity_id = :id"
                ),
                {"id": pending_transfer["id"]},
            )
            assert result.rowcount == 1
    harness.use_payload(feed([{**OUT, "description": "WEB DEBIT"}]))
    harness.sync(connection_id)
    assert [row["status"] for row in _rows(client, target)] == []


@pytest.mark.parametrize("requested", [False, True])
def test_ai_transfer_answer_leaves_the_bank_pair_for_purser(
    card_feed: tuple[Harness, str],
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    requested: bool,
) -> None:
    harness, connection_id = card_feed
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    harness.use_payload(_payload(outgoing=[OUT], incoming=[CREDIT]))
    harness.sync(connection_id)
    (debit,) = _rows(client, CHECKING)
    (credit,) = _rows(client, CARD_A)
    assert len(client.get("/matching/transfer-candidates").json()) == 1

    with monkeypatch.context() as ai:
        _ai_env(ai, "openai")
        seen: list[dict] = []
        transport = _mock_ai_transport('{"category": "transfer", "confidence": 0.99}', seen)
        ai.setattr(httpx, "Client", partial(RealHttpxClient, transport=transport))
        if requested:
            response = client.post("/categorize/ask", json={"transaction_ids": [debit["id"]]})
        else:
            response = client.post("/categorize/run")
        assert response.status_code == 200, response.text
        assert any("EXAMPLE AUTOPAY" in call["messages"][0]["content"] for call in seen)
        if requested:
            assert response.json()["results"][0]["outcome"] == "transfer"
        else:
            assert response.json()["ai"] == 0
    config.get_settings.cache_clear()

    assert _rows(client, CHECKING) == [debit]
    assert _rows(client, CARD_A) == [credit]
    assert len(client.get("/matching/transfer-candidates").json()) == 1
    _recommendation_to_transfer(client)
    existing = _rows(client, CHECKING)
    assert len(existing) == 1 and existing[0]["is_transfer"]

    # A later request leaves the already linked transfer alone.
    with monkeypatch.context() as ai:
        _ai_env(ai, "openai")
        seen: list[dict] = []
        transport = _mock_ai_transport('{"category": "transfer", "confidence": 0.99}', seen)
        ai.setattr(httpx, "Client", partial(RealHttpxClient, transport=transport))
        response = client.post("/categorize/ask", json={"transaction_ids": [existing[0]["id"]]})
        assert response.status_code == 200, response.text
        assert response.json()["results"][0]["outcome"] == "skipped"
        assert seen == []
    config.get_settings.cache_clear()
    assert _rows(client, CHECKING) == existing


@pytest.mark.parametrize(
    ("posted_description", "unrelated_credit_timing", "entry"),
    [
        (None, None, "converted"),
        ("FINAL BANK CREDIT", None, "converted"),
        ("EXAMPLE AUTOPAY REF XX15", None, "converted"),
        ("FINAL BANK CREDIT", "before_manual_post", "converted"),
        ("FINAL BANK CREDIT", "with_masked_pending", "converted"),
        ("FINAL BANK CREDIT", "during_manual_post", "converted"),
        (None, None, "linked"),
        ("FINAL BANK CREDIT", None, "linked"),
        ("EXAMPLE AUTOPAY REF XX15", None, "linked"),
        (None, None, "corrected"),
        ("FINAL BANK CREDIT", None, "corrected"),
        ("EXAMPLE AUTOPAY REF XX15", None, "corrected"),
    ],
)
def test_posting_a_pending_bank_transfer_by_hand_does_not_clear_its_bank_side(
    card_feed: tuple[Harness, str],
    client: TestClient,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    posted_description: str | None,
    unrelated_credit_timing: str | None,
    entry: str,
) -> None:
    harness, connection_id = card_feed
    bank_day = today() - timedelta(days=3)
    debit = {**OUT, "posted": _recent_epoch(3)}
    credit = {**CREDIT, "posted": _recent_epoch(3), "description": "EXAMPLE AUTOPAY REF 4815"}
    pending = {**credit, "pending": True}
    unrelated_credit = {
        **credit,
        "id": "unrelated-credit",
        "posted": _recent_epoch(4),
        "description": "UNRELATED CREDIT",
    }
    already_booked = [unrelated_credit] if unrelated_credit_timing == "before_manual_post" else []
    harness.use_payload(_payload(incoming=[pending, *already_booked]))
    harness.sync(connection_id)
    (receipt,) = [row for row in _rows(client, CARD_A) if row["status"] == "pending"]
    card_side = receipt
    if entry == "converted":
        client.patch(
            f"/transactions/{receipt['id']}", json={"category": f"[{CHECKING}]"}
        ).raise_for_status()
        (card_side,) = [row for row in _rows(client, CARD_A) if row["is_transfer"]]
    post_during_sync = unrelated_credit_timing == "during_manual_post"
    if not post_during_sync:
        client.post(f"/transactions/{card_side['id']}/post").raise_for_status()
    if entry == "corrected":
        correction = client.patch(
            f"/transactions/{card_side['id']}", json={"payee": "Corrected payment memo"}
        )
        correction.raise_for_status()
        card_side = correction.json()
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    harness.use_payload(_payload(outgoing=[debit], incoming=[pending, *already_booked]))
    harness.sync(connection_id)
    (bank_debit,) = [row for row in _rows(client, CHECKING) if not row["is_transfer"]]
    response = client.post(
        "/matching/confirm-transfer",
        json={"outgoing_id": bank_debit["id"], "incoming_id": card_side["id"]},
    )
    assert response.status_code == 200, response.text
    (transfer,) = [row for row in _rows(client, CARD_A) if row["is_transfer"]]
    schedule_id = _transfer_schedule(
        client,
        name="EXAMPLE AUTOPAY",
        day=bank_day.day,
        dtstart=bank_day.isoformat(),
        amount="-1200.00",
        counterparty_account=CARD_A,
    )
    with get_sessionmaker()() as session:
        expected = ledger.create_transfer(
            session,
            from_account_ref=CHECKING,
            to_account_ref=CARD_A,
            amount=Decimal("1200.00"),
            date=bank_day,
            description="EXAMPLE AUTOPAY",
            requested_status=core_ledger.Status.EXPECTED,
            origin=core_ledger.Origin.RULE,
            token=None,
            schedule_id=UUID(schedule_id),
            occurrence_date=bank_day,
        )
        session.commit()
        expected_id = str(expected.id)
    assert client.put("/config", json={"auto_match": "when_certain"}).status_code == 200
    _nightly()
    assert _confirmed_events_for(migrated_engine, expected_id) == 0

    # The bank may mask the pending reference before it posts the credit.
    masked_description = "EXAMPLE AUTOPAY REF XX15"
    masked_pending = {**pending, "description": masked_description}
    new_credits = (
        [unrelated_credit]
        if unrelated_credit_timing in ("with_masked_pending", "during_manual_post")
        else []
    )
    already_booked.extend(new_credits)
    harness.use_payload(_payload(outgoing=[debit], incoming=[masked_pending, *already_booked]))
    masked_duplicates = importer._masked_duplicates

    def post_during_masked_lookup(
        session: Session,
        account: Account,
        tx_date: date,
        amount: Decimal,
        description: str,
    ) -> dict[UUID, Transaction]:
        matched_ids = masked_duplicates(session, account, tx_date, amount, description)
        if description == masked_description:
            assert set(matched_ids) == {UUID(transfer["id"])}
            client.post(f"/transactions/{transfer['id']}/post").raise_for_status()
        return matched_ids

    with monkeypatch.context() as patch:
        if post_during_sync:
            patch.setattr(importer, "_masked_duplicates", post_during_masked_lookup)
        masked_result = harness.sync(connection_id)
    assert masked_result["imported"] == len(new_credits)
    assert masked_result["voided_pendings"] == 0
    assert masked_result["skipped_masked_duplicate"] == 1
    card_rows = _rows(client, CARD_A)
    assert len(card_rows) == 1 + len(already_booked)
    (waiting_transfer,) = [row for row in card_rows if row["is_transfer"]]
    assert waiting_transfer["id"] == transfer["id"] and waiting_transfer["status"] == "posted"
    assert waiting_transfer["clearing_status"] == "pending"
    assert _confirmed_events_for(migrated_engine, expected_id) == 0

    # A manual Post preserves the ledger transfer while the bank omits
    # the pending receipt and has yet to send its posted copy.
    harness.use_payload(_payload(outgoing=[debit], incoming=already_booked))
    assert harness.sync(connection_id)["voided_pendings"] == 0
    assert len(_rows(client, CARD_A)) == 1 + len(already_booked)
    assert [row["id"] for row in _rows(client, CARD_A) if row["is_transfer"]] == [transfer["id"]]
    assert _confirmed_events_for(migrated_engine, expected_id) == 0
    posted_receipt = {**credit, "description": posted_description or credit["description"]}
    harness.use_payload(_payload(outgoing=[debit], incoming=[posted_receipt, *already_booked]))
    result = harness.sync(connection_id)
    assert _confirmed_events_for(migrated_engine, expected_id) == 1, _matches(
        migrated_engine, expected_id
    )
    assert result["voided_pendings"] == int(posted_description == "FINAL BANK CREDIT")
    (posted,) = [row for row in _rows(client, CARD_A) if row["is_transfer"]]
    assert len(_rows(client, CARD_A)) == 1 + len(already_booked)
    assert posted["status"] == "posted" and posted["is_transfer"]
    assert posted["id"] == transfer["id"]
    assert (posted["clearing_status"], posted["clearing_date"]) == ("cleared", bank_day.isoformat())
    assert _rows(client, CHECKING)[0]["id"] == posted["id"]
    harness.sync(connection_id)
    assert _confirmed_events_for(migrated_engine, expected_id) == 1
    assert [row["id"] for row in _rows(client, CARD_A) if row["is_transfer"]] == [posted["id"]]
    assert len(_rows(client, CARD_A)) == 1 + len(already_booked)


@pytest.mark.parametrize("bank_posts_receipt", [False, True])
def test_post_after_replacement_selection_preserves_the_bank_rows(
    card_feed: tuple[Harness, str],
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    bank_posts_receipt: bool,
) -> None:
    harness, connection_id = card_feed
    pending = {**CREDIT, "posted": _recent_epoch(3), "pending": True}
    unrelated_credit = {
        **CREDIT,
        "id": "unrelated-credit",
        "posted": _recent_epoch(4),
        "description": "UNRELATED CREDIT",
    }
    harness.use_payload(_payload(incoming=[pending, unrelated_credit]))
    harness.sync(connection_id)
    (receipt,) = [row for row in _rows(client, CARD_A) if row["status"] == "pending"]
    client.patch(
        f"/transactions/{receipt['id']}", json={"category": f"[{CHECKING}]"}
    ).raise_for_status()
    (transfer,) = [row for row in _rows(client, CARD_A) if row["is_transfer"]]
    original_void = reconcile.void_pending

    def post_before_void(session: Session, tx: Transaction, **options: Any) -> bool:
        assert str(tx.id) == transfer["id"]
        successor = options["successor"]
        if bank_posts_receipt:
            assert successor is None
        else:
            assert successor.description == "UNRELATED CREDIT"
        client.post(f"/transactions/{tx.id}/post").raise_for_status()
        return original_void(session, tx, **options)

    receipt_on_post = {**CREDIT, "posted": _recent_epoch(2), "description": "FINAL BANK CREDIT"}
    incoming = [unrelated_credit, receipt_on_post] if bank_posts_receipt else [unrelated_credit]
    harness.use_payload(_payload(incoming=incoming))
    with monkeypatch.context() as patch:
        patch.setattr(reconcile, "void_pending", post_before_void)
        assert harness.sync(connection_id)["voided_pendings"] == int(bank_posts_receipt)
    rows = _rows(client, CARD_A)
    assert len(rows) == 2
    (posted_transfer,) = [row for row in rows if row["is_transfer"]]
    assert posted_transfer["status"] == "posted"
    assert posted_transfer["description"] == (
        receipt_on_post["description"] if bank_posts_receipt else transfer["description"]
    )
    assert any(row["description"] == "UNRELATED CREDIT" and not row["is_transfer"] for row in rows)
    harness.sync(connection_id)
    assert len(_rows(client, CARD_A)) == 2


@pytest.mark.parametrize("masked", [False, True])
def test_post_after_import_snapshot_keeps_the_recognized_bank_receipt(
    card_feed: tuple[Harness, str],
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    masked: bool,
) -> None:
    harness, connection_id = card_feed
    credit = {**CREDIT, "posted": _recent_epoch(3), "description": "EXAMPLE AUTOPAY REF 4815"}
    unrelated_credit = {
        **CREDIT,
        "id": "unrelated-credit",
        "posted": _recent_epoch(4),
        "description": "UNRELATED CREDIT",
    }
    harness.use_payload(_payload(incoming=[{**credit, "pending": True}]))
    harness.sync(connection_id)
    (receipt,) = _rows(client, CARD_A)
    client.patch(
        f"/transactions/{receipt['id']}", json={"category": f"[{CHECKING}]"}
    ).raise_for_status()
    converted_pending_receipts = reconcile.converted_pending_receipts

    def post_after_snapshot(
        session: Session, account_ids: list[UUID], **options: Any
    ) -> dict[UUID, Transaction]:
        rows = converted_pending_receipts(session, account_ids, **options)
        if options.get("include_open") and UUID(receipt["id"]) in rows:
            assert rows[UUID(receipt["id"])].status == "pending"
            client.post(f"/transactions/{receipt['id']}/post").raise_for_status()
        return rows

    bank_receipt = {**credit, "description": "EXAMPLE AUTOPAY REF XX15"} if masked else credit
    harness.use_payload(_payload(incoming=[bank_receipt, unrelated_credit]))
    with monkeypatch.context() as patch:
        patch.setattr(reconcile, "converted_pending_receipts", post_after_snapshot)
        result = harness.sync(connection_id)
    assert result["imported"] == 1 and result["voided_pendings"] == 0
    with get_sessionmaker()() as session:
        transfer = session.get_one(Transaction, UUID(receipt["id"]))
        assert len(transfers.posted_backed_sides(session, transfer)) == 1
    for _ in range(2):
        rows = _rows(client, CARD_A)
        assert len(rows) == 2
        assert any(row["id"] == receipt["id"] and row["status"] == "posted" for row in rows)
        assert any(
            row["description"] == "UNRELATED CREDIT" and not row["is_transfer"] for row in rows
        )
        assert harness.sync(connection_id)["imported"] == 0
