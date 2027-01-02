"""Bank feed settings use current provider evidence and keep the ledger on failure."""

from datetime import timedelta

import httpx
import pytest

from purser.feed import links
from tests import test_feed
from tests.conftest import today
from tests.test_feed import FeedHarness, account_of, make_broken_transport, multi_payload_of

feed_env = test_feed.feed_env
harness = test_feed.harness


def test_quiet_link_is_verified_and_recovers_after_a_confirmed_omission(
    harness: FeedHarness,
) -> None:
    quiet = account_of([], account_id="quiet", balance="0.00")
    other = account_of([], account_id="other", balance="0.00")
    harness.use_payload(multi_payload_of([quiet, other]))
    connection = harness.connect()
    harness.sync(connection)
    account = harness.map_new(connection, "quiet", "assets.quiet")["account_id"]
    other_id = harness.map_new(connection, "other", "assets.other")["account_id"]
    url = f"/accounts/{account}/bank-feed"

    before = harness.client.get(url).json()
    assert before["state"] == "connected"
    assert before["institution"] == "Demo Bank"
    assert before["last_success_at"]
    assert before["amount_preview"]["illustration"] is True

    harness.use_payload({"accounts": [other], "errors": ["Data partially available"]})
    harness.sync(connection)
    partial = harness.client.get(url).json()
    assert partial["cause"] == "provider_failure"
    assert partial["last_success_at"] == before["last_success_at"]

    harness.use_payload(multi_payload_of([other]))
    harness.sync(connection)
    missing = harness.client.get(url).json()
    assert missing["state"] == "sync_problem"
    assert missing["cause"] == "account_missing"
    assert missing["last_success_at"] == before["last_success_at"]
    attention = harness.client.get("/connections/inventory", params={"attention": True}).json()
    (item,) = [
        login for c in attention if c["connection_id"] == connection for login in c["logins"]
    ]
    assert item["account_id"] == account
    assert item["action"] == "relink"
    assert account in item["settings_url"]

    harness.use_transport(make_broken_transport(httpx.Response(503)))
    refused = harness.client.post(f"/connections/{connection}/sync")
    assert refused.status_code == 422
    failed = harness.client.get(url).json()
    assert failed["cause"] == "provider_failure"
    assert failed["last_success_at"] == before["last_success_at"]
    attention = harness.client.get("/connections/inventory", params={"attention": True}).json()
    (item,) = [
        login for c in attention if c["connection_id"] == connection for login in c["logins"]
    ]
    assert item["account_id"] is None

    harness.use_payload(multi_payload_of([quiet, other]))
    harness.sync(connection)
    assert harness.client.get(url).json()["state"] == "connected"
    assert harness.client.get(f"/accounts/{account}").json()["transfer_alert"]["days"] == 7
    assert (
        harness.client.patch(f"/accounts/{other_id}", json={"transfer_alert_days": 14}).status_code
        == 200
    )
    assert harness.client.post(f"{url}/disconnect", json={"confirm": False}).status_code == 422
    assert harness.client.post(f"{url}/disconnect", json={"confirm": True}).status_code == 204
    assert harness.client.post(f"{url}/disconnect", json={"confirm": True}).status_code == 204
    assert harness.client.get(url).json()["state"] == "manual"
    assert harness.client.get(f"/accounts/{account}").json()["transfer_alert"]["days"] == 0
    assert harness.client.get(f"/accounts/{other_id}/bank-feed").json()["state"] == "connected"
    assert (
        harness.client.post(
            f"/accounts/{other_id}/bank-feed/disconnect", json={"confirm": True}
        ).status_code
        == 204
    )
    assert harness.client.get(f"/accounts/{other_id}").json()["transfer_alert"]["days"] == 14


def test_replacement_requires_verification_and_imports_from_the_inclusive_date(
    harness: FeedHarness,
) -> None:
    first = account_of([], account_id="first")
    older = test_feed._old_tx(4, "-2.50", "Earlier expense")
    boundary = test_feed._old_tx(3, "-12.50", "Boundary expense")
    replacement = account_of([older, boundary], account_id="replacement")
    harness.use_payload(multi_payload_of([first, replacement]))
    connection = harness.connect()
    harness.sync(connection)
    account_id = harness.map_new(connection, "first", "assets.everyday")["account_id"]
    url = f"/connections/{connection}/map"
    body = {
        "account_id": account_id,
        "external_id": "replacement",
        "feed_start": (today() - timedelta(days=3)).isoformat(),
    }
    harness.use_payload(multi_payload_of([first]))
    refused = harness.client.post(url, json=body)
    assert refused.status_code == 409
    assert refused.json()["detail"] == "Unable to verify this account"
    assert harness.client.get(f"/accounts/{account_id}").json()["external_id"] == "first"

    harness.use_payload(multi_payload_of([first, replacement]))
    assert harness.client.post(url, json=body).status_code == 200
    detail = harness.client.get(f"/accounts/{account_id}").json()
    assert detail["external_id"] == "replacement"
    assert detail["feed_start"] == body["feed_start"]
    assert detail["balance"] == "-12.5000"


def test_partial_list_can_verify_present_account_but_cannot_confirm_omission() -> None:
    payload = {
        "accounts": [{"id": "quiet", "balance": "0"}],
        "connections": [{"conn_id": "another-bank"}],
        "errlist": [{"code": "act.failed", "account_id": "other"}],
    }
    observed = links.listing(payload, complete=True)
    assert not observed.complete
    assert observed.verify("quiet") == payload["accounts"][0]
    assert observed.verify("other") is None
    assert not links.listing({"accounts": []}, complete=False).complete


@pytest.mark.parametrize("complete", [True, False])
def test_ambiguous_and_malformed_account_lists_are_not_complete(complete: bool) -> None:
    observed = links.listing(
        {"accounts": [{"id": "duplicate"}, {"id": "duplicate"}, {"name": "No ID"}]},
        complete=complete,
    )
    assert observed.verify("duplicate") is None
    assert not observed.complete


def test_previews_use_the_importers_cost_interpretation() -> None:
    from decimal import Decimal

    example = links.cost_basis_preview("USD", {})
    assert example["illustration"]
    assert example["total_cost"] == Decimal("50")
    assert example["per_share_cost"] == Decimal("500")
    actual = links.cost_basis_preview(
        "USD",
        {"holdings": [{"symbol": "EX", "shares": "2", "cost_basis": "15", "market_value": "25"}]},
    )
    assert not actual["illustration"]
    assert actual["total_gain"] == Decimal("10")
    assert actual["per_share_gain"] == Decimal("-5")
    assert links.amount_preview("USD", {"transactions": [{"amount": "-4.50"}]})[
        "reverse_amount"
    ] == Decimal("4.50")


def test_legacy_mapping_has_no_success_from_an_unclassified_archive(harness: FeedHarness) -> None:
    import uuid

    from purser import db
    from purser.feed import service
    from purser.models import Account

    quiet = multi_payload_of([account_of([], account_id="quiet", balance="0.00")])
    harness.use_payload(quiet)
    connection = harness.connect()
    account = harness.client.post(
        "/accounts", json={"name": "Quiet", "path": "assets.quiet", "type": "checking"}
    ).json()["id"]
    with db.get_sessionmaker()() as session:
        row = session.get(Account, uuid.UUID(account))
        assert row is not None
        row.connection_id = uuid.UUID(connection)
        row.external_id = "quiet"
        service._archive_payload(session, row.connection_id, quiet)
        session.commit()
    url = f"/accounts/{account}/bank-feed"
    before = harness.client.get(url).json()
    assert before["cause"] == "unverified"
    assert before["last_success_at"] is None
    harness.sync(connection)
    after = harness.client.get(url).json()
    assert after["state"] == "connected"
    assert after["last_success_at"]
