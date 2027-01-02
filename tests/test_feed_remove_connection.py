"""Removing a SimpleFIN connection (#1124, decision 207). Synthetic data only.

First pinned: what happens to rows the ledger already holds when a removed
connection's account is mapped onto a new connection that delivers the same
history. A row's identity is a keyed content hash that includes the bank's
account id, so the answer depends on whether the Bridge gives the same id
under a new access, which cannot be checked against the published demo. The
answer: under the same id nothing comes in twice; under a new id everything
does, so mapping onto an account that already has rows proposes a feed start
the day after its last row."""

import base64
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, text

from tests import test_feed
from tests.test_feed import FeedHarness, _epoch, _recent_epoch, payload_of

feed_env = test_feed.feed_env
harness = test_feed.harness

ROWS = [
    {"id": "r1", "posted": _epoch(20), "amount": "-12.34", "description": "Coffee"},
    {"id": "r2", "posted": _epoch(10), "amount": "-45.00", "description": "Groceries"},
    {"id": "r3", "posted": _epoch(3), "amount": "1500.00", "description": "Payroll"},
]
# ROWS' newest row is dated 2026-06-20 (_epoch is a June 2026 day).
DAY_AFTER_LAST = "2026-06-21"
LATER = {"id": "r4", "posted": _epoch(25), "amount": "-9.99", "description": "Later"}


def _rows(engine: Engine, account_id: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT COUNT(DISTINCT t.id) FROM transactions t "
                    "JOIN postings p ON p.transaction_id = t.id "
                    "WHERE p.account_id = :a AND t.origin = 'import' AND t.status <> 'void'"
                ),
                {"a": account_id},
            ).scalar_one()
        )


def _connected(harness: FeedHarness) -> tuple[str, str]:
    """A SimpleFIN connection whose one account feeds a new checking account
    holding ROWS: (connection id, account id)."""
    harness.use_payload(payload_of(ROWS))
    connection_id = harness.connect()
    harness.sync(connection_id)
    account_id = harness.map_new(connection_id, "Demo Checking", f"assets.c{uuid.uuid4().hex[:8]}")[
        "account_id"
    ]
    return connection_id, account_id


def _remove(harness: FeedHarness, connection_id: str) -> Any:
    resp = harness.client.post(f"/connections/{connection_id}/remove", json={"confirm": True})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _map_existing(
    harness: FeedHarness, connection_id: str, external_id: str, account_id: str, **extra: Any
) -> Any:
    resp = harness.client.post(
        f"/connections/{connection_id}/map",
        json={"external_id": external_id, "account_id": account_id, **extra},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _ref_of(connection_id: str) -> str:
    """The plan's ref for the one account a connection delivers."""
    from purser import db
    from purser.feed import proposals

    with db.get_sessionmaker()() as session:
        (ref,) = [p.ref for p in proposals.plan(session) if str(p.connection_id) == connection_id]
        return ref


def _reconnect(harness: FeedHarness, rows: list[dict[str, Any]], external_id: str) -> str:
    harness.use_payload(payload_of(rows, account_id=external_id))
    connection_id = harness.connect()
    harness.sync(connection_id)
    return connection_id


@pytest.mark.parametrize("new_external_id", ["Demo Checking", "Demo Checking 2"])
def test_a_new_connection_mapped_onto_the_old_account_reimports_only_under_a_new_id(
    harness: FeedHarness, migrated_engine: Engine, new_external_id: str
) -> None:
    """No feed start: the same history comes back through a new access. Under
    the same account id the identities match and nothing comes in twice;
    under a new id every row does."""
    first, account_id = _connected(harness)
    assert _rows(migrated_engine, account_id) == len(ROWS)
    _remove(harness, first)

    second = _reconnect(harness, ROWS, new_external_id)
    _map_existing(harness, second, new_external_id, account_id)
    harness.sync(second)

    expected = len(ROWS) if new_external_id == "Demo Checking" else 2 * len(ROWS)
    assert _rows(migrated_engine, account_id) == expected


def test_a_feed_start_after_the_last_row_keeps_a_new_id_from_reimporting(
    harness: FeedHarness, migrated_engine: Engine
) -> None:
    """Mapped with the proposed feed start (the day after the account's last
    row), the new connection's copy of that history is skipped and a row the
    bank posts later still comes in."""
    first, account_id = _connected(harness)
    _remove(harness, first)

    second = _reconnect(harness, [*ROWS, LATER], "Demo Checking 2")
    accounts = harness.client.get("/accounts?include_proposed_feed_start=true").json()
    (proposed,) = [a["proposed_feed_start"] for a in accounts if a["id"] == account_id]
    assert proposed == DAY_AFTER_LAST
    _map_existing(harness, second, "Demo Checking 2", account_id, feed_start=proposed)
    assert _rows(migrated_engine, account_id) == len(ROWS) + 1


def test_removal_keeps_every_row_and_stops_the_connection(
    harness: FeedHarness, migrated_engine: Engine
) -> None:
    """The account keeps its rows and becomes manual; the stored access is
    cleared and the connection disabled, so it leaves the inventory and the
    login problems; both steps are audited. A second removal is a 409."""
    from purser import db
    from purser.feed import health, inventory
    from purser.models import Account, AuditLog, Connection

    connection_id, account_id = _connected(harness)
    answer = _remove(harness, connection_id)

    assert answer["connection_id"] == connection_id
    assert _rows(migrated_engine, account_id) == len(ROWS)
    with db.get_sessionmaker()() as session:
        account = session.get(Account, uuid.UUID(account_id))
        connection = session.get(Connection, uuid.UUID(connection_id))
        assert account is not None and connection is not None
        assert (account.connection_id, account.external_id) == (None, None)
        assert answer["unmapped_accounts"] == [account.path]
        assert (connection.status, connection.credential_enc) == ("disabled", None)
        # Other tests' connections stay in this database: look at this one.
        listed = {c["connection_id"] for c in inventory.feed_inventory(session, redact=False)}
        assert connection.id not in listed
        assert all(p["conn_id"] != str(connection.id) for p in health.login_problems(session))
        unmap = (
            session.query(AuditLog).filter_by(action="account.unmap", entity_id=account.id).one()
        )
        assert unmap.before_after["after"]["reason"] == "connection_removed"
        removed = (
            session.query(AuditLog)
            .filter_by(action="connection.remove", entity_id=connection.id)
            .one()
        )
        assert removed.before_after["after"] == {
            "provider": "simplefin",
            "unmapped_accounts": [account.path],
        }

    again = harness.client.post(f"/connections/{connection_id}/remove", json={"confirm": True})
    assert again.status_code == 409, again.text


def test_removal_needs_a_confirm_and_admin_scope(harness: FeedHarness) -> None:
    connection_id, _account_id = _connected(harness)
    unconfirmed = harness.client.post(f"/connections/{connection_id}/remove", json={})
    assert unconfirmed.status_code == 422
    assert "confirm first" in unconfirmed.text

    def token(scopes: list[str]) -> dict[str, str]:
        minted = harness.client.post("/tokens", json={"name": "t", "scopes": scopes})
        assert minted.status_code in (200, 201), minted.text
        return {"Authorization": f"Bearer {minted.json()['token']}"}

    url = f"/connections/{connection_id}/remove"
    for scopes in (["read"], ["read", "write"]):
        resp = harness.client.post(url, json={"confirm": True}, headers=token(scopes))
        assert resp.status_code == 403, (scopes, resp.text)
    resp = harness.client.post(url, json={"confirm": True}, headers=token(["read", "admin"]))
    assert resp.status_code == 200, resp.text


def test_a_plaid_link_is_removed_on_its_own_route(
    harness: FeedHarness, migrated_engine: Engine
) -> None:
    with migrated_engine.begin() as conn:
        plaid_id = conn.execute(
            text(
                "INSERT INTO connections (provider, status) VALUES ('plaid', 'active') RETURNING id"
            )
        ).scalar_one()
    resp = harness.client.post(f"/connections/{plaid_id}/remove", json={"confirm": True})
    assert resp.status_code == 409
    assert "Plaid page" in resp.text


def test_an_agent_mapping_line_takes_the_proposed_feed_start(
    harness: FeedHarness, migrated_engine: Engine
) -> None:
    """The agent's mapping plan, through map_accounts: a line onto an
    existing account that has rows imports from the day after its last row
    unless it gives a day; an account with its own feed start keeps it."""
    first, account_id = _connected(harness)
    _remove(harness, first)
    new_connection = _reconnect(harness, [*ROWS, LATER], "Demo Checking 2")
    # Other tests' connections stay in this database: take this one's line.
    second = _ref_of(new_connection)
    plan = harness.client.post("/connections/map-accounts", json={}).json()["plan"]
    (line,) = [p for p in plan if p["ref"] == second]

    def lines(**extra: Any) -> list[dict[str, Any]]:
        return [{"ref": line["ref"], "account": account_id, **extra}]

    dry = harness.client.post(
        "/connections/map-accounts", json={"accounts": lines(), "dry_run": True}
    )
    assert dry.status_code == 200, dry.text
    assert dry.json()["results"][0]["feed_start"] == DAY_AFTER_LAST
    chosen = harness.client.post(
        "/connections/map-accounts",
        json={"accounts": lines(feed_start="2026-06-24"), "dry_run": True},
    )
    assert chosen.json()["results"][0]["feed_start"] == "2026-06-24"

    # An own feed start older than the last row (a manual/feed boundary, say)
    # does not stand in the way: the later date is proposed.
    own = harness.client.patch(f"/accounts/{account_id}", json={"feed_start": "2026-06-01"})
    assert own.status_code == 200, own.text
    accounts = harness.client.get("/accounts?include_proposed_feed_start=true").json()
    (mine,) = [a for a in accounts if a["id"] == account_id]
    assert (mine["feed_start"], mine["proposed_feed_start"]) == ("2026-06-01", DAY_AFTER_LAST)
    applied = harness.client.post("/connections/map-accounts", json={"accounts": lines()})
    assert applied.status_code == 200, applied.text
    assert applied.json()["results"][0]["feed_start"] == DAY_AFTER_LAST
    assert _rows(migrated_engine, account_id) == len(ROWS) + 1

    # An own feed start already later than the last row stands.
    later = harness.client.patch(f"/accounts/{account_id}", json={"feed_start": "2026-07-01"})
    assert later.status_code == 200, later.text
    accounts = harness.client.get("/accounts?include_proposed_feed_start=true").json()
    (mine,) = [a for a in accounts if a["id"] == account_id]
    assert (mine["feed_start"], mine["proposed_feed_start"]) == ("2026-07-01", None)


def _statuses(engine: Engine, account_id: str) -> list[tuple[str, str]]:
    with engine.connect() as conn:
        return sorted(
            (str(r.status), str(r.amount))
            for r in conn.execute(
                text(
                    "SELECT DISTINCT t.id, t.status, p.amount FROM transactions t "
                    "JOIN postings p ON p.transaction_id = t.id "
                    "WHERE p.account_id = :a AND t.origin = 'import' AND t.status <> 'void'"
                ),
                {"a": account_id},
            )
        )


def _move_to_new_connection(
    harness: FeedHarness,
    account_id: str,
    rows: list[dict[str, Any]],
    external_id: str = "Demo Checking 2",
) -> str:
    """Map the account onto a new connection (by default one that names the
    bank account differently), with the proposed feed start, and sync it."""
    second = _reconnect(harness, rows, external_id)
    accounts = harness.client.get("/accounts?include_proposed_feed_start=true").json()
    (proposed,) = [a["proposed_feed_start"] for a in accounts if a["id"] == account_id]
    _map_existing(harness, second, external_id, account_id, feed_start=proposed)
    harness.sync(second)
    return str(proposed)


def _seeded(harness: FeedHarness, rows: list[dict[str, Any]]) -> tuple[str, str]:
    harness.use_payload(payload_of(rows))
    first = harness.connect()
    harness.sync(first)
    account_id = harness.map_new(first, "Demo Checking", f"assets.c{uuid.uuid4().hex[:8]}")[
        "account_id"
    ]
    _remove(harness, first)
    return first, account_id


def test_a_pending_newer_than_the_last_posted_row_is_replaced_by_its_posted_copy(
    harness: FeedHarness, migrated_engine: Engine
) -> None:
    """The proposal stands on posted rows only: a pending the old connection
    left open stays inside the new window, and its posted copy replaces it."""
    posted = [
        {"id": "a", "posted": _recent_epoch(5), "amount": "-10.00", "description": "Lunch"},
        {"id": "b", "posted": _recent_epoch(4), "amount": "-15.00", "description": "Books"},
    ]
    pending = {
        "id": "p",
        "posted": _recent_epoch(2),
        "amount": "-20.00",
        "description": "Fuel",
        "pending": True,
    }
    _first, account_id = _seeded(harness, [*posted, pending])
    assert ("pending", "-20.0000") in _statuses(migrated_engine, account_id)

    settled = {key: value for key, value in pending.items() if key != "pending"}
    _move_to_new_connection(harness, account_id, [*posted, settled])
    assert _statuses(migrated_engine, account_id) == [
        ("posted", "-10.0000"),
        ("posted", "-15.0000"),
        ("posted", "-20.0000"),
    ]


def test_a_pending_older_than_the_feed_start_stays_pending(
    harness: FeedHarness, migrated_engine: Engine
) -> None:
    """A pending dated before the account's feed start is not the feed's: the
    new connection's sweep leaves it alone (decision 40, amended by 207), so
    its amount is kept until a person voids or matches it."""
    rows = [
        {"id": "a", "posted": _recent_epoch(5), "amount": "-10.00", "description": "Lunch"},
        {
            "id": "p",
            "posted": _recent_epoch(4),
            "amount": "-20.00",
            "description": "Fuel",
            "pending": True,
        },
        {"id": "b", "posted": _recent_epoch(3), "amount": "-15.00", "description": "Books"},
    ]
    _first, account_id = _seeded(harness, rows)
    settled = [{key: value for key, value in r.items() if key != "pending"} for r in rows]
    _move_to_new_connection(harness, account_id, settled)
    assert _statuses(migrated_engine, account_id) == [
        ("pending", "-20.0000"),
        ("posted", "-10.0000"),
        ("posted", "-15.0000"),
    ]


def test_every_posted_row_counts_for_the_proposal_a_merged_transfer_too(
    harness: FeedHarness, migrated_engine: Engine
) -> None:
    """A transfer the auto-linker merged is a system row: it is the account's
    last row, so the proposal is the day after it."""
    from datetime import date
    from decimal import Decimal

    from purser import db
    from purser import ledger as ledger_service
    from purser.core import ledger as core
    from purser.feed import importer, service
    from purser.models import Account

    _first, account_id = _seeded(harness, ROWS)
    with db.get_sessionmaker()() as session:
        account = session.get(Account, uuid.UUID(account_id))
        assert account is not None
        category = importer._uncategorized(session, income=False)
        ledger_service.create_flat_transaction(
            session,
            account_ref=account.path,
            category_ref=str(category.id),
            amount=Decimal("-50.00"),
            date=date(2026, 6, 26),
            requested_status=core.Status.POSTED,
            origin=core.Origin.SYSTEM,
            token=None,
        )
        session.commit()
        assert service.proposed_feed_start(session, account) == date(2026, 6, 27)


def test_a_removed_connection_takes_no_mapping_and_says_it_no_longer_syncs(
    harness: FeedHarness,
) -> None:
    first, account_id = _connected(harness)
    _remove(harness, first)
    mapped = harness.client.post(
        f"/connections/{first}/map", json={"external_id": "Demo Checking", "account_id": account_id}
    )
    assert mapped.status_code == 422
    assert "removed" in mapped.text
    synced = harness.client.post(f"/connections/{first}/sync")
    assert synced.status_code == 422
    assert "removed" in synced.text


@pytest.mark.parametrize("external_id", ["Demo Checking", "Demo Checking 2"])
def test_a_pending_before_the_start_is_replaced_by_a_copy_posted_after_it(
    harness: FeedHarness, migrated_engine: Engine, external_id: str
) -> None:
    """A pending dated before the feed start is never voided as vanished, but
    when the bank posts it on or after the start its posted copy still
    replaces it: one row, the right balance, under either account id."""
    lunch = {"id": "a", "posted": _recent_epoch(5), "amount": "-10.00", "description": "Lunch"}
    fuel = {"id": "p", "posted": _recent_epoch(4), "amount": "-20.00", "description": "Fuel"}
    books = {"id": "b", "posted": _recent_epoch(3), "amount": "-15.00", "description": "Books"}
    _first, account_id = _seeded(harness, [lunch, {**fuel, "pending": True}, books])
    posted_late = {**fuel, "posted": _recent_epoch(1)}
    _move_to_new_connection(harness, account_id, [lunch, books, posted_late], external_id)
    assert _statuses(migrated_engine, account_id) == [
        ("posted", "-10.0000"),
        ("posted", "-15.0000"),
        ("posted", "-20.0000"),
    ]


def test_two_simplefin_connections_share_a_joint_account(
    harness: FeedHarness, migrated_engine: Engine
) -> None:
    """Each Bridge access has its own accounts, mapping and daily budget (#1716)."""
    joint = test_feed.account_of(ROWS, account_id="Joint")
    personal = test_feed.account_of([LATER], account_id="Personal")
    feeds = {"first": [joint], "second": [joint, personal]}

    def bridge(request: httpx.Request) -> httpx.Response:
        for key, accounts in feeds.items():
            if request.url.path == f"/claim/{key}":
                return httpx.Response(200, text=f"{test_feed.ACCESS_URL}/{key}")
            if request.url.path == f"/simplefin/{key}/accounts":
                return httpx.Response(200, json=test_feed.multi_payload_of(accounts))
        return httpx.Response(404)

    harness.use_transport(httpx.MockTransport(bridge))

    def add(key: str) -> str:
        token = base64.b64encode(f"https://bridge.example.com/claim/{key}".encode()).decode()
        result = harness.client.post("/connections", json={"setup_token": token})
        assert result.status_code == 201, result.text
        cid = result.json()["id"]
        harness.sync(cid)
        return cid

    first = add("first")
    shared = harness.map_new(first, "Joint", "assets.joint")["account_id"]
    second = add("second")
    assert second != first
    discovered = harness.client.get(f"/connections/{second}/discovered").json()
    assert {d["external_id"]: d["mapped_account_id"] for d in discovered} == {
        "Joint": None,
        "Personal": None,
    }
    ignored = harness.client.post(
        f"/connections/{second}/ignore", json={"external_id": "Joint", "ignored": True}
    )
    assert ignored.is_success, ignored.text
    own = harness.map_new(second, "Personal", "assets.personal")["account_id"]
    assert _rows(migrated_engine, own) == 1
    assert _rows(migrated_engine, shared) == len(ROWS)

    for _ in range(24 - harness.health_of(second)["fetches_today"]):
        harness.sync(second)
    refused = harness.client.post(f"/connections/{second}/sync")
    assert refused.status_code == 422 and "rate limit" in refused.text
    harness.sync(first)

    assert _remove(harness, second)["unmapped_accounts"] == ["assets.personal"]
    assert _rows(migrated_engine, own) == 1
    joint["transactions"] = [*ROWS, LATER]
    harness.sync(first)
    assert _rows(migrated_engine, shared) == len(ROWS) + 1
