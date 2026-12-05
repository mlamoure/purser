"""SimpleFIN Bridge refuses Purser's own access (#1098, decision 203).

When the access URL answers 401, 402 or 403 (the person revoked it at the
Bridge, or the subscription lapsed) every sync fails and writes no completed
sync, so nothing read from one could say so. The failed sync's event carries
the refusal; Needs attention lists one Bank connections item for the
connection, and the inventory says what to do, until the next completed sync.
Synthetic data only."""

from typing import Any
from uuid import uuid4

import httpx
import pytest

from tests import test_feed
from tests.test_feed import FeedHarness, make_broken_transport
from tests.test_feed_health import _connected, _payload, _sync

feed_env = test_feed.feed_env
harness = test_feed.harness


def _attention_items(connection_id: str) -> list[dict[str, object]]:
    from purser import db
    from purser.feed import health

    with db.get_sessionmaker()() as session:
        return [
            p
            for p in health.login_problems(session)
            if str(p["connection_id"]) == connection_id and p["code"] == health.ACCESS_CODE
        ]


def _bank_problem_count(harness: FeedHarness) -> int:
    summary = harness.client.get("/attention/summary").json()
    return int(next(t["count"] for t in summary["types"] if t["key"] == "bank_connections"))


def _feed_status_and_digest() -> tuple[dict[str, Any], dict[str, Any]]:
    from purser import db, digest
    from purser.feed import inventory

    with db.get_sessionmaker()() as session:
        return inventory.feed_status(session), dict(digest.whats_new(session)["feed"])


def _refused(harness: FeedHarness, connection_id: str, status: int) -> None:
    harness.use_transport(make_broken_transport(httpx.Response(status)))
    resp = harness.client.post(f"/connections/{connection_id}/sync")
    assert resp.status_code >= 400, resp.text


@pytest.mark.parametrize("status", [401, 402, 403])
def test_a_refusal_is_a_bank_connections_item_until_the_next_completed_sync(
    harness: FeedHarness, status: int
) -> None:
    from purser.feed.providers import simplefin as simplefin_provider

    payload = _payload()
    bank_name = f"Example Bank {uuid4().hex}"
    payload["connections"] = [{**payload["connections"][0], "name": bank_name}]
    connection_id = _connected(harness, payload)
    # The summary counts all connections. The digest omits the bank name on a
    # Bridge refusal, so measure this connection's change against its baseline.
    baseline_count = _bank_problem_count(harness)
    refused_entry = {
        "institution": None,
        "code": "con.access",
        "message": simplefin_provider.ACCESS_REFUSED,
    }
    _, initial_feed = _feed_status_and_digest()
    baseline_refusals = initial_feed["needs_login"].count(refused_entry)
    assert _attention_items(connection_id) == []
    _refused(harness, connection_id, status)
    _refused(harness, connection_id, status)  # every sync fails the same way: one item
    (item,) = _attention_items(connection_id)
    assert item["action"] == "simplefin_bridge"
    assert item["message"] == simplefin_provider.ACCESS_REFUSED
    assert _bank_problem_count(harness) == baseline_count + 1
    inventory = harness.client.get("/connections/inventory").json()
    (entry,) = [c for c in inventory if c["connection_id"] == connection_id]
    assert entry["access_refused"] == simplefin_provider.ACCESS_REFUSED
    # An agent's feed_status and the digest say so too, never "ok".
    status_, feed = _feed_status_and_digest()
    (login,) = [lg for lg in status_["logins"] if lg.get("institution") == bank_name]
    assert (login["status"], login["issue"], login["action"]) == (
        "needs_login",
        simplefin_provider.ACCESS_REFUSED,
        "simplefin_bridge",
    )
    assert feed["needs_login"].count(refused_entry) == baseline_refusals + 1

    # Renewed at the Bridge: the next completed sync clears it by itself.
    _sync(harness, connection_id, payload)
    assert _bank_problem_count(harness) == baseline_count
    assert _attention_items(connection_id) == []
    inventory = harness.client.get("/connections/inventory").json()
    (entry,) = [c for c in inventory if c["connection_id"] == connection_id]
    assert entry["access_refused"] is None
    status_, feed = _feed_status_and_digest()
    (login,) = [lg for lg in status_["logins"] if lg.get("institution") == bank_name]
    assert login["status"] == "ok"
    assert feed["needs_login"].count(refused_entry) == baseline_refusals


def test_another_failure_is_no_refusal(harness: FeedHarness) -> None:
    """A server error or a transport failure is not Purser's access refused:
    it stays the existing sync.failed, with nothing in Needs attention."""
    connection_id = _connected(harness, _payload())
    _refused(harness, connection_id, 500)
    assert _attention_items(connection_id) == []
    _refused(harness, connection_id, 403)
    assert len(_attention_items(connection_id)) == 1
    # A later failure of another kind is the newest: the refusal is no longer
    # what the connection's latest failure says.
    _refused(harness, connection_id, 500)
    assert _attention_items(connection_id) == []
