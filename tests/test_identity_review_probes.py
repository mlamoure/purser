"""Regression coverage for transaction identity at concurrent and replay boundaries."""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event as Gate

from jsonschema import Draft202012Validator
from sqlalchemy import select

from purser import event_catalog, transaction_identity
from purser.models import Event
from tests.conftest import today
from tests.event_receiver import Receiver, new_secret
from tests.test_categorize_ask import (
    DINING,
    GROCERIES,
    _ai,
    _ask,
    _row,
    book,  # noqa: F401
    provider,  # noqa: F401
)
from tests.test_event_subscriptions import ORIGIN, _allow, _deliver, _poll, _subscribe, _token
from tests.test_feed import (
    _recent_epoch,
    feed_env,  # noqa: F401
    harness,  # noqa: F401
    payload_of,
)
from tests.test_historical_edits import apply, preview
from tests.test_matching import _imported
from tests.test_mcp import _mcp_raw
from tests.test_statement_balance import _card_schedule, _instances
from tests.test_transfer_pair_suggestions import (
    CHECKING,
    live_server,  # noqa: F401
    seeded,  # noqa: F401
)


def test_ai_returns_public_id(book, provider, client, monkeypatch):  # noqa: F811
    _ai(monkeypatch)
    first = _row(client, "Example Market", category=DINING, status="posted")
    (result,) = _ask(client, [first])["results"]
    assert result["outcome"] == "changed" and result["new_category"] == GROCERIES
    assert result["transaction_id"] == result["current_id"] == first


def test_balance_series_returns_public_id(seeded, client, live_server):  # noqa: F811
    result = client.post(
        "/transactions",
        json={
            "account": CHECKING,
            "category": "expenses.utilities",
            "amount": "-25.00",
            "status": "posted",
            "date": today().isoformat(),
        },
    )
    assert result.status_code == 201, result.text
    first = result.json()["id"]
    corrected = client.patch(f"/transactions/{first}", json={"amount": "-24.00"})
    assert corrected.status_code == 200, corrected.text
    token = client.post("/tokens", json={"name": "Example reader", "scopes": ["read"]}).json()[
        "token"
    ]
    series = _mcp_raw(
        live_server.url, token, "read_series", {"uri": f"purser://balance-history/{CHECKING}/30d"}
    )
    assert not series.is_error, series.content
    points = json.loads(series.content[0].text)["points"]
    (changed,) = [point for point in points if point["delta"] == "-24.0000"]
    assert changed["transaction_id"] == first


def test_fractional_pending_id_is_retained(harness):  # noqa: F811
    row = {
        "id": "example-pending",
        "posted": _recent_epoch(2),
        "amount": "-20.00001",
        "description": "Example charge",
    }
    path = "assets.checking"
    harness.use_payload(payload_of([{**row, "pending": True}]))
    connection = harness.connect()
    harness.map_new(connection, "Demo Checking", path)
    harness.sync(connection)
    (pending,) = harness.client.get(
        "/transactions", params={"account": path, "status": "pending"}
    ).json()["items"]
    harness.use_payload(payload_of([{**row, "id": "example-posted", "posted": _recent_epoch(1)}]))
    assert harness.sync(connection)["voided_pendings"] == 1
    posted = harness.client.get(f"/transactions/{pending['id']}").json()
    assert posted["status"] == "posted"
    assert posted["id"] == pending["id"]


def test_legacy_restore_replay_validates_after_purge(
    seeded,  # noqa: F811
    client,
    db_session,
    monkeypatch,
):
    name = "transaction.restored"
    caller = _token(client)
    receiver = Receiver(new_secret())
    receiver.install(monkeypatch)
    _allow(client, ORIGIN)
    subscribed = _subscribe(caller, receiver.secrets[0], name=name)
    result = client.post(
        "/transactions",
        json={
            "account": CHECKING,
            "category": "expenses.utilities",
            "amount": "-25.00",
            "status": "posted",
            "date": today().isoformat(),
        },
    )
    assert result.status_code == 201, result.text
    first = result.json()["id"]
    result = client.post(f"/transactions/{first}/void")
    assert result.status_code == 200, result.text
    result = client.post(f"/transactions/{first}/restore")
    assert result.status_code == 200, result.text
    # Represent a retained pre-upgrade event whose referenced rows were purged.
    # No ledger mutation is required to simulate the lookup outcome.
    row = db_session.scalar(select(Event).where(Event.type == name))
    row.transaction_refs = None
    row.payload = {**row.payload, "original_id": "910373af-72bc-4d89-88ec-d34db47c8291"}
    db_session.commit()

    assert _deliver(client)["delivered"] == 1
    assert not receiver.unverified
    (callback,) = receiver.bodies()
    (polled,) = _poll(caller, subscribed["cursor"], name=name)["events"]
    kind = event_catalog.get(name)
    schema = Draft202012Validator(kind.payload_schema())
    for occurrence in (callback, polled):
        schema.validate(occurrence["data"])
        assert occurrence["data"]["original_id"] is None


def test_void_waiting_for_correction_uses_latest_row(seeded, client, monkeypatch):  # noqa: F811
    result = client.post(
        "/transactions",
        json={
            "account": CHECKING,
            "category": "expenses.utilities",
            "amount": "-25.00",
            "status": "posted",
            "date": today().isoformat(),
        },
    )
    assert result.status_code == 201, result.text
    first = result.json()["id"]
    resolved, corrected = Gate(), Gate()
    original_resolve = transaction_identity.resolve

    def pause_first_resolution(*args, **kwargs):
        exact = original_resolve(*args, **kwargs)
        if not resolved.is_set():
            resolved.set()
            assert corrected.wait(timeout=10)
        return exact

    monkeypatch.setattr(transaction_identity, "resolve", pause_first_resolution)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending_void = executor.submit(client.post, f"/transactions/{first}/void")
        try:
            assert resolved.wait(timeout=10)
            edit = client.patch(f"/transactions/{first}", json={"amount": "-24.00"})
            assert edit.status_code == 200, edit.text
        finally:
            corrected.set()
        void = pending_void.result(timeout=10)
    assert void.status_code == 200, void.text
    assert void.json()["id"] == first


def test_link_preview_is_empty_when_a_saved_row_is_missing(admin_client, live_server):  # noqa: F811
    args = {"transaction_ids": [str(uuid.uuid4()), str(uuid.uuid4())]}
    response = admin_client.post("/matching/link-preview", json=args)
    assert response.status_code == 200, response.text
    assert response.json()["rule"] is None

    token = admin_client.post(
        "/tokens", json={"name": "Example reader", "scopes": ["read"]}
    ).json()["token"]
    result = _mcp_raw(live_server.url, token, "preview_link_rule", args)
    assert not result.is_error, result.content
    assert json.loads(result.content[0].text)["rule"] is None


def test_statement_balance_accepts_reopened_public_id(seeded, client, migrated_engine):  # noqa: F811
    purchase = client.post(
        "/transactions",
        json={
            "account": "liabilities.card",
            "category": "expenses.utilities",
            "amount": "-340.00",
            "status": "posted",
            "date": today().isoformat(),
        },
    )
    assert purchase.status_code == 201, purchase.text
    sid = _card_schedule(client, rrule="FREQ=MONTHLY", dtstart=today() - timedelta(days=2))
    entry = _instances(client, sid)[0]
    bank = _imported(client, migrated_engine, CHECKING, entry["amount"], today())
    match = client.post(
        "/matching/match", json={"expected_id": entry["transaction_id"], "posted_id": bank}
    )
    assert match.status_code == 200, match.text
    unmatch = client.post(f"/matching/{match.json()['id']}/unmatch")
    assert unmatch.status_code == 200, unmatch.text
    reopened = unmatch.json()["recreated_expected_id"]
    assert reopened == entry["transaction_id"]
    response = client.post(
        "/schedules/statement-balance",
        json={
            "transaction_id": reopened,
            "statement_balance": "300.00",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["transaction_id"] == reopened


def test_agent_fragment_restore_does_not_restore_anchor(
    seeded,  # noqa: F811
    client,
    migrated_engine,
    live_server,  # noqa: F811
):
    anchor = _imported(client, migrated_engine, CHECKING, "-100", today())
    fragment = _imported(client, migrated_engine, CHECKING, "-20", today())
    body = {
        "source_ids": [fragment],
        "amount": "-120",
        "lines": [
            {"category": "expenses.utilities", "amount": "-90"},
            {"category": "expenses.utilities", "amount": "-30"},
        ],
    }
    p = preview(client, anchor, body)
    merged = apply(client, anchor, body, p)
    assert merged.status_code == 200, merged.text
    response = client.delete(
        f"/transactions/{anchor}/split", params={"category": "expenses.utilities"}
    )
    assert response.status_code == 200, response.text
    response = client.post(f"/transactions/{anchor}/void")
    assert response.status_code == 200, response.text
    original = client.post(f"/transactions/{fragment}/restore")
    assert original.status_code == 422 and "absorbed by an edit" in original.text
    token = client.post(
        "/tokens", json={"name": "Example writer", "scopes": ["read", "write"]}
    ).json()["token"]
    result = _mcp_raw(
        live_server.url, token, "void_transaction", {"transaction_id": fragment, "restore": True}
    )
    assert result.is_error and "absorbed by an edit" in result.content[0].text, result.content
    survivor = client.get(f"/transactions/{anchor}").json()
    assert survivor["amount"] == "0.0000" and survivor["id"] == anchor
    assert survivor["void"] is not None
