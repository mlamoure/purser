"""Account read authority includes bank truth, without connection administration (#505)."""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Event as ThreadEvent
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import func, select

from purser import audit, crypto, db, ledger
from purser.core import ledger as core
from purser.feed import simplefin
from purser.feed.snapshot import _bank_time, _money
from purser.models import (
    Account,
    AccountReconciliation,
    AuditLog,
    Connection,
    RawFetch,
    Transaction,
)
from tests import test_mcp
from tests.conftest import now, today
from tests.revision_rows import live_revision_id

live_server = test_mcp.live_server
PATH = "assets.snapshot"
EXTERNAL = "BANK-PRIVATE-123456789"
BANK_AT = datetime(2026, 9, 10, 15, 42, 31, tzinfo=UTC)


def _bank(**changes: Any) -> dict[str, Any]:
    return {
        "id": EXTERNAL,
        "name": "Private Bank Account 123456789",
        "balance": "100.00",
        "available-balance": "75.00",
        "currency": "USD",
        "balance-date": int(BANK_AT.timestamp()),
        **changes,
    }


def _archive(connection_id: uuid.UUID, accounts: list[dict[str, Any]]) -> uuid.UUID:
    with db.get_sessionmaker()() as session:
        raw = RawFetch(
            connection_id=connection_id,
            content_hash=uuid.uuid4().hex,
            payload_enc=crypto.encrypt_json({"accounts": accounts}),
        )
        session.add(raw)
        session.commit()
        return raw.id


@pytest.fixture
def connected(admin_client: TestClient) -> tuple[uuid.UUID, uuid.UUID]:
    with db.get_sessionmaker()() as session:
        connection = Connection(provider="simplefin", status="active")
        session.add(connection)
        session.flush()
        account = ledger.create_account(
            session,
            name="Snapshot",
            type_="checking",
            path=PATH,
            connection_id=connection.id,
            external_id=EXTERNAL,
            actor_token_id=None,
        )
        ledger.create_account(
            session,
            name="Groceries",
            type_="category_expense",
            path="expenses.groceries",
            actor_token_id=None,
        )
        session.commit()
        return account.id, connection.id


def _feed_transaction(
    amount: str,
    status: core.Status,
    raw_id: uuid.UUID | None,
    *,
    account: str = PATH,
    description: str | None = None,
) -> str:
    with db.get_sessionmaker().begin() as session:
        tx = ledger.create_flat_transaction(
            session,
            account_ref=account,
            category_ref="expenses.groceries",
            amount=Decimal(amount),
            date=today(),
            description=description,
            requested_status=status,
            origin=core.Origin.IMPORT,
            token=None,
            source_fetch_id=raw_id,
            content_hash=uuid.uuid4().hex,
        )
        return str(tx.id)


def _token(client: TestClient, scopes: list[str]) -> str:
    response = client.post("/tokens", json={"name": "snapshot-reader", "scopes": scopes})
    assert response.status_code == 201, response.text
    return str(response.json()["token"])


def _snapshot(client: TestClient, account_id: uuid.UUID, token: str) -> dict[str, Any]:
    response = client.get(
        f"/accounts/{account_id}/balance", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 200, response.text
    return response.json()["bank_snapshot"]


def _financial_counts() -> tuple[int, ...]:
    with db.get_sessionmaker()() as session:
        counts = [
            session.scalar(select(func.count()).select_from(model)) or 0
            for model in (Transaction, RawFetch, AccountReconciliation)
        ]
        counts.append(
            session.scalar(
                select(func.count()).select_from(AuditLog).where(AuditLog.kind == "change")
            )
            or 0
        )
        return tuple(counts)


def test_read_contract_rest_mcp_and_no_financial_writes(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    live_server: test_mcp.LiveServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_id, connection_id = connected
    _archive(connection_id, [_bank(), _bank(id="OTHER-ACCOUNT", balance="987654.32")])
    reader = _token(admin_client, ["read"])

    def no_network(*args: Any, **kwargs: Any) -> None:
        pytest.fail("a balance read must not call SimpleFIN")

    monkeypatch.setattr(simplefin, "fetch_accounts", no_network)
    before = _financial_counts()
    headers = {"Authorization": f"Bearer {reader}"}
    snapshot = _snapshot(admin_client, account_id, reader)
    detail = admin_client.get(f"/accounts/{account_id}", headers=headers).json()
    assert detail["bank_snapshot"] == snapshot
    assert detail["external_id"] is None and detail["connection_id"] is None
    result, historical = test_mcp._mcp_call(
        live_server.url,
        reader,
        [
            ("account_balance", {"account": PATH}),
            ("account_balance", {"account": str(account_id), "as_of": "2020-01-01"}),
        ],
    )
    assert result["bank_snapshot"] == historical["bank_snapshot"] == snapshot
    assert historical["as_of"] == "2020-01-01"
    assert snapshot["kind"] == "latest"
    assert snapshot["balance"] == "100.00"
    assert snapshot["available_balance"] == "75.00"
    assert snapshot["currency"] == "USD"
    assert snapshot["source"] == "simplefin"
    assert snapshot["balance_at"] == BANK_AT.isoformat().replace("+00:00", "Z")
    assert snapshot["fetched_at"] != snapshot["balance_at"]
    assert snapshot["time_precision"] == "timestamp"
    assert snapshot["comparison"]["ledger_cutoff"] == "today"
    for secret in (EXTERNAL, "123456789", "OTHER-ACCOUNT", "987654.32", str(connection_id)):
        assert secret not in json.dumps(result)
    assert len(json.dumps(result)) < 2000  # compact account answer, not a feed dump
    assert _financial_counts() == before
    assert (
        admin_client.get(f"/connections/{connection_id}/discovered", headers=headers).status_code
        == 403
    )
    assert (
        admin_client.patch(
            f"/accounts/{account_id}", headers=headers, json={"drift_basis_override": "posted_only"}
        ).status_code
        == 403
    )
    # Read auditing remains present; it is not a financial mutation.
    with db.get_sessionmaker()() as session:
        assert session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.kind == "read", AuditLog.action == "mcp.account_balance")
        )


def test_unauthorized_and_unknown_accounts(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    live_server: test_mcp.LiveServer,
) -> None:
    account_id, _ = connected
    reader = _token(admin_client, ["read"])
    writer = _token(admin_client, ["write"])
    for suffix in ("", "/balance"):
        url = f"/accounts/{account_id}{suffix}"
        assert admin_client.get(url, headers={"Authorization": "Bearer invalid"}).status_code == 401
        assert (
            admin_client.get(url, headers={"Authorization": f"Bearer {writer}"}).status_code == 403
        )
        assert (
            admin_client.get(
                f"/accounts/{uuid.uuid4()}{suffix}", headers={"Authorization": f"Bearer {reader}"}
            ).status_code
            == 404
        )
    (refused,) = test_mcp._mcp_call(
        live_server.url, writer, [("account_balance", {"account": PATH})]
    )
    assert "error" in refused
    admin_client.cookies.clear()
    assert admin_client.get(f"/accounts/{account_id}/balance").status_code == 401


@pytest.mark.parametrize(
    "pin,selected,not_cleared,residual",
    [
        ("posted_only", "100", "-15", "0"),
        ("pending_inclusive", "85", "0", "-15"),
    ],
)
def test_basis_exact_difference_even_when_other_basis_matches(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    pin: str,
    selected: str,
    not_cleared: str,
    residual: str,
) -> None:
    account_id, connection_id = connected
    raw_id = _archive(connection_id, [_bank()])
    _feed_transaction("100", core.Status.POSTED, raw_id)
    pending_id = _feed_transaction("-15", core.Status.PENDING, raw_id)
    assert (
        admin_client.patch(
            f"/accounts/{account_id}", json={"drift_basis_override": pin}
        ).status_code
        == 200
    )
    result = _snapshot(admin_client, account_id, _token(admin_client, ["read"]))
    comparison = result["comparison"]
    assert Decimal(comparison["posted_balance"]) == Decimal("100")
    assert Decimal(comparison["pending_inclusive_balance"]) == Decimal("85")
    assert Decimal(comparison["ledger_balance"]) == Decimal(selected)
    assert Decimal(comparison["difference"]) == Decimal("-15")
    assert comparison["pending_at_bank_count"] == 1
    assert Decimal(comparison["pending_at_bank_total"]) == Decimal("-15")
    assert Decimal(comparison["cleared_balance"]) == Decimal("100")
    assert Decimal(comparison["not_cleared_total"]) == Decimal(not_cleared)
    assert Decimal(comparison["unexplained_difference"]) == Decimal(residual)
    view = admin_client.get("/transactions", params={"account": PATH, "status": "unmatched"}).json()
    assert [row["id"] for row in view["items"]] == ([pending_id] if pin == "posted_only" else [])
    assert comparison["basis"] == pin and comparison["basis_pinned"] is True
    assert comparison["basis_learned"] == "posted_only"
    assert comparison["matches_either_basis"] is True


@pytest.mark.parametrize(
    "value,state",
    [(None, "missing"), ("100.00", "reported"), ("0.00", "reported"), ("NaN", "invalid")],
)
def test_available_is_independent(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    value: str | None,
    state: str,
) -> None:
    account_id, connection_id = connected
    _archive(connection_id, [_bank(**{"available-balance": value})])
    result = _snapshot(admin_client, account_id, _token(admin_client, ["read"]))
    assert result["available_balance_status"] == state
    assert result["available_balance"] == (value if state == "reported" else None)


@pytest.mark.parametrize(
    "changes,status,reason",
    [
        ({"balance": None}, "balance_missing", "no_bank_balance"),
        ({"balance": "Infinity"}, "balance_invalid", "no_bank_balance"),
        ({"currency": "EUR"}, "ok", "currency_mismatch"),
    ],
)
def test_unknown_values_never_become_zero(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    changes: dict[str, Any],
    status: str,
    reason: str,
) -> None:
    account_id, connection_id = connected
    _archive(connection_id, [_bank(**changes)])
    result = _snapshot(admin_client, account_id, _token(admin_client, ["read"]))
    assert result["status"] == status
    assert result["comparison"] is None and result["comparison_unavailable"] == reason
    if "balance" in changes:
        assert result["balance"] is None


@pytest.mark.parametrize(
    "state",
    [
        "not_connected",
        "account_closed",
        "connection_disabled",
        "no_snapshot",
        "account_missing",
        "ambiguous_account",
    ],
)
def test_unavailable_states(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    state: str,
) -> None:
    account_id, connection_id = connected
    if state != "no_snapshot":
        _archive(
            connection_id,
            []
            if state == "account_missing"
            else [_bank(), _bank()]
            if state == "ambiguous_account"
            else [_bank()],
        )
    with db.get_sessionmaker()() as session:
        account = session.get(Account, account_id)
        assert account is not None
        if state == "not_connected":
            account.connection_id = None
            account.external_id = None
        elif state == "account_closed":
            account.closed_at = now()
        elif state == "connection_disabled":
            connection = session.get(Connection, connection_id)
            assert connection is not None
            connection.status = "disabled"
        session.commit()
    result = _snapshot(admin_client, account_id, _token(admin_client, ["read"]))
    assert result["status"] == result["comparison_unavailable"] == state
    assert result["balance"] is None and result["comparison"] is None


def test_completed_sync_wins_over_newer_partial_fetch(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
) -> None:
    account_id, connection_id = connected
    full = _archive(connection_id, [_bank()])
    with db.get_sessionmaker()() as session:
        audit.record(
            session,
            actor_token_id=None,
            action="connection.sync",
            entity_type="connection",
            entity_id=connection_id,
            after={"raw_fetch_id": str(full)},
        )
        session.commit()
    _archive(connection_id, [_bank(id="OTHER", balance="999.00")])
    result = _snapshot(admin_client, account_id, _token(admin_client, ["read"]))
    assert result["balance"] == "100.00"


def test_inventory_reads_the_other_balances_when_a_bank_timestamp_is_out_of_range(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    _, connection_id = connected
    _archive(
        connection_id,
        [
            _bank(id="GOOD"),
            _bank(id="TOO-LATE", **{"balance-date": 10**30}),
            _bank(id="TOO-EARLY", **{"balance-date": -(10**30)}),
        ],
    )

    response = admin_client.get("/connections/inventory")
    assert response.status_code == 200, response.text
    connection = next(c for c in response.json() if c["connection_id"] == str(connection_id))
    accounts = [a for login in connection["logins"] for a in login["accounts"]]
    assert {a["external_id"]: a["balance_date"] for a in accounts} == {
        "GOOD": BANK_AT.date().isoformat(),
        "TOO-LATE": None,
        "TOO-EARLY": None,
    }


@pytest.mark.parametrize(
    "raw,precision",
    [("2026-09-10", "date"), (None, "unknown"), ("nonsense", "unknown"), (10**30, "unknown")],
)
def test_time_uncertainty_and_freshness(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    raw: object,
    precision: str,
) -> None:
    account_id, connection_id = connected
    _archive(connection_id, [_bank(**{"balance-date": raw})])
    result = _snapshot(admin_client, account_id, _token(admin_client, ["read"]))
    assert result["time_precision"] == precision and result["balance_at"] is None
    assert result["freshness"] == ("stale" if precision == "date" else "unknown")


@given(st.integers(min_value=1, max_value=253402300799))
def test_epoch_precision_is_preserved(epoch: int) -> None:
    instant, day = _bank_time(epoch)
    assert instant is not None and int(instant.timestamp()) == epoch
    assert day == instant.date()


@pytest.mark.parametrize("raw", [None, True, "NaN", "Infinity", "not money"])
def test_invalid_money_is_unknown(raw: object) -> None:
    assert _money(raw) is None


def test_offset_timestamp_does_not_invent_bank_timezone() -> None:
    instant, day = _bank_time("2026-09-10T23:42:31-04:00")
    assert instant is not None and instant.isoformat() == "2026-09-10T23:42:31-04:00"
    assert day == date(2026, 9, 11)


def test_fractional_epoch_retains_precision() -> None:
    instant, _ = _bank_time("1789054951.125")
    assert instant is not None and instant.microsecond == 125000


@pytest.mark.parametrize("raw", ["1E+999999", "0.00001", "10000000000000000"])
def test_money_outside_ledger_precision_is_unknown(raw: str) -> None:
    assert _money(raw) is None


@pytest.mark.parametrize(
    "account_type,cash,comparable",
    [
        ("credit_card", False, True),
        ("brokerage", False, True),
        ("brokerage", True, True),
        ("loan", False, True),
        ("property", False, False),
    ],
)
def test_account_type_does_not_hide_reported_balances(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    account_type: str,
    cash: bool,
    comparable: bool,
) -> None:
    account_id, connection_id = connected
    _archive(connection_id, [_bank(balance="-100.00", **{"available-balance": "900.00"})])
    with db.get_sessionmaker()() as session:
        account = session.get(Account, account_id)
        assert account is not None
        account.type = account_type
        if account_type == "brokerage":
            # Every brokerage account has a kind (decision 336).
            account.investment_kind = account.investment_group = "brokerage"
            account.tax_treatment = "taxable"
        if cash:
            account.holdings_source = "manual"
            account.balance_true_up = False  # feed holdings only (decision 119)
            account.feed_balance_is_cash = True
        session.commit()
    result = _snapshot(admin_client, account_id, _token(admin_client, ["read"]))
    assert result["balance"] == "-100.00"
    assert result["available_balance"] == "900.00"
    assert (result["comparison"] is not None) == comparable
    assert result["comparison_unavailable"] == (None if comparable else "account_type")


def test_reused_provider_id_in_another_connection_cannot_leak(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
) -> None:
    account_id, connection_id = connected
    _archive(connection_id, [_bank()])
    with db.get_sessionmaker()() as session:
        other = Connection(provider="simplefin", status="active")
        session.add(other)
        session.commit()
        other_id = other.id
    _archive(other_id, [_bank(balance="987654.32")])
    assert (
        _snapshot(admin_client, account_id, _token(admin_client, ["read"]))["balance"] == "100.00"
    )


def test_basis_history_is_read_but_not_changed(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
) -> None:
    account_id, connection_id = connected
    raw_id = _archive(connection_id, [_bank()])
    with db.get_sessionmaker()() as session:
        # Pending-inclusive delta holds steady; posted-only moves. The last
        # observation alone would prefer posted-only by absolute difference.
        for i, (posted, pending) in enumerate((("70", "90"), ("80", "90"), ("95", "90"))):
            session.add(
                AuditLog(
                    at=BANK_AT + timedelta(seconds=i),
                    action="connection.sync",
                    entity_type="connection",
                    entity_id=connection_id,
                    before_after={
                        "after": {
                            "raw_fetch_id": str(raw_id),
                            "balance_drift": {
                                str(account_id): {
                                    "reported": "100",
                                    "posted": posted,
                                    "pending": pending,
                                    "basis": "pending_inclusive",
                                }
                            },
                        }
                    },
                )
            )
        session.commit()
    reader = _token(admin_client, ["read"])
    before = _financial_counts()
    first = _snapshot(admin_client, account_id, reader)
    second = _snapshot(admin_client, account_id, reader)
    assert first == second
    assert first["comparison"]["basis_learned"] == "pending_inclusive"
    assert first["comparison"]["basis_pinned"] is False
    assert _financial_counts() == before


def test_not_cleared_view_and_comparison_today(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    live_server: test_mcp.LiveServer,
) -> None:
    account_id, connection_id = connected
    _archive(connection_id, [_bank(balance="0", **{"balance-date": today().isoformat()})])
    entries = []
    for amount, status, days in (
        ("-38.40", "posted", 0),
        ("-50.00", "posted", 0),
        ("-19.00", "expected", 0),
        ("-200.00", "posted", 1),
    ):
        response = admin_client.post(
            "/transactions",
            json={
                "account": PATH,
                "category": "expenses.groceries",
                "amount": amount,
                "date": (today() + timedelta(days=days)).isoformat(),
                "status": status,
            },
        )
        assert response.status_code == 201, response.text
        entries.append(response.json()["id"])

    result = admin_client.get(f"/accounts/{account_id}").json()["bank_snapshot"]
    comparison = result["comparison"]
    assert comparison["ledger_cutoff"] == "today"
    assert Decimal(comparison["purser_balance"]) == Decimal("-107.40")
    assert comparison["not_cleared_count"] == 3
    assert Decimal(comparison["not_cleared_total"]) == Decimal("-107.40")
    assert Decimal(comparison["unexplained_difference"]) == 0
    view = admin_client.get("/transactions", params={"account": PATH, "status": "unmatched"})
    assert view.status_code == 200, view.text
    assert {row["id"] for row in view.json()["items"]} == set(entries[:3])
    assert {row["clearing_status"] for row in view.json()["items"]} == {"not_cleared"}
    upcoming = admin_client.get("/transactions", params={"account": PATH, "status": "upcoming"})
    assert upcoming.status_code == 200, upcoming.text
    assert [row["id"] for row in upcoming.json()["items"]] == entries[3:]

    union = ["pending", "posted", "unmatched", "upcoming"]
    page = admin_client.get("/transactions", params={"account": PATH, "status": union})
    assert {row["id"] for row in page.json()["items"]} == set(entries)

    agent_balance, agent_rows, agent_union = test_mcp._mcp_call(
        live_server.url,
        _token(admin_client, ["read"]),
        [
            ("account_balance", {"account": PATH}),
            ("search_transactions", {"account": PATH, "status": ["unmatched"]}),
            ("search_transactions", {"account": PATH, "status": union}),
        ],
    )
    assert agent_balance["bank_snapshot"]["comparison"] == comparison
    assert len(json.dumps(agent_balance)) < 2000
    assert {row["id"] for row in agent_rows["items"]} == set(entries[:3])
    assert {row["clearing_status"] for row in agent_rows["items"]} == {"not_cleared"}
    assert {row["id"] for row in agent_union["items"]} == set(entries)


def test_pending_locally_posted_is_still_pending_at_the_bank(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    account_id, connection_id = connected
    raw_id = _archive(connection_id, [_bank(balance=None)])
    pending_id = _feed_transaction("-10", core.Status.PENDING, raw_id)
    response = admin_client.patch(
        f"/accounts/{account_id}", json={"drift_basis_override": "posted_only"}
    )
    assert response.status_code == 200, response.text

    for ledger_status in ("pending", "posted"):
        entry = admin_client.get(f"/transactions/{pending_id}").json()
        assert entry["status"] == ledger_status
        assert entry["clearing_status"] == "pending"
        snapshot = admin_client.get(f"/accounts/{account_id}").json()["bank_snapshot"]
        assert snapshot["comparison"] is None
        assert snapshot["register_balance"]["not_cleared_count"] == 1
        assert Decimal(snapshot["register_balance"]["not_cleared_total"]) == Decimal("-10")
        page = admin_client.get("/transactions", params={"account": PATH, "status": "unmatched"})
        assert page.json()["items"][0]["clearing_status"] == "pending"
        if ledger_status == "pending":
            response = admin_client.post(f"/transactions/{pending_id}/post")
            assert response.status_code == 200, response.text
            audit.prune_expired(now() + timedelta(days=3660))


def test_bank_posts_a_locally_posted_pending_without_a_second_movement(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    from purser.feed import importer

    account_id, connection_id = connected
    stamp = int(datetime.combine(today(), datetime.min.time(), UTC).timestamp())
    pending = {
        "id": "synthetic-debit",
        "amount": "-10",
        "description": "Synthetic store",
        "posted": 0,
        "transacted_at": stamp,
        "pending": True,
    }

    def import_report(transaction: dict[str, Any], balance: str) -> None:
        raw = _archive(connection_id, [_bank(balance=balance, transactions=[transaction])])
        with db.get_sessionmaker().begin() as session:
            fetch = session.get(RawFetch, raw)
            assert fetch is not None
            importer.import_fetch(session, fetch, window_start=today())

    pin = admin_client.patch(
        f"/accounts/{account_id}", json={"drift_basis_override": "posted_only"}
    )
    assert pin.status_code == 200, pin.text
    import_report(pending, "0")
    [row] = admin_client.get("/transactions", params={"account": PATH}).json()["items"]
    response = admin_client.post(f"/transactions/{row['id']}/post")
    assert response.status_code == 200, response.text
    assert response.json()["clearing_status"] == "pending"
    import_report({**pending, "pending": False, "posted": stamp}, "-10")
    # A later sync can leave the settled transaction out of its window.
    _archive(connection_id, [_bank(balance="-10", transactions=[])])
    [after] = admin_client.get("/transactions", params={"account": PATH}).json()["items"]
    assert (after["id"], after["clearing_status"]) == (row["id"], "cleared")
    bank = admin_client.get(f"/accounts/{account_id}").json()["bank_snapshot"]["comparison"]
    assert bank["not_cleared_count"] == 0
    assert Decimal(bank["purser_balance"]) == Decimal("-10")


def test_file_history_only_contributes_when_its_edited_split_waits(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    account_id, connection_id = connected
    savings = "assets.snapshot_savings"
    savings_external = "SYNTHETIC-SAVINGS"
    older = today() - timedelta(days=20)
    with db.get_sessionmaker().begin() as session:
        checking = session.get(Account, account_id)
        assert checking is not None
        checking.feed_start = today() - timedelta(days=2)
        savings_account = ledger.create_account(
            session,
            name="Snapshot Savings",
            type_="savings",
            path=savings,
            connection_id=connection_id,
            external_id=savings_external,
            actor_token_id=None,
        )
        savings_account.feed_start = today() - timedelta(days=30)
        savings_id = savings_account.id

    content = (
        "!Account\nNFile Checking\nTBank\n^\n!Type:Bank\n"
        f"D{older:%m/%d/%Y}\nT-10.00\nCX\nPOlder Expense\nLGroceries\n^\n"
        f"D{today():%m/%d/%Y}\nT-15.00\nCX\nPRecent Expense\nLGroceries\n^\n"
        f"D{older:%m/%d/%Y}\nT-20.00\nCX\nPOlder Transfer\nL[File Savings]\n^\n"
        f"D{today():%m/%d/%Y}\nT-30.00\nCX\nPRecent Transfer\nL[File Savings]\n^\n"
        "!Account\nNFile Savings\nTBank\n^\n!Type:Bank\n"
        f"D{older:%m/%d/%Y}\nT20.00\nCX\nPOlder Transfer\nL[File Checking]\n^\n"
        f"D{today():%m/%d/%Y}\nT30.00\nCX\nPRecent Transfer\nL[File Checking]\n^\n"
    )
    imported = admin_client.post(
        "/import/qif",
        json={"content": content, "account_map": {"File Checking": PATH, "File Savings": savings}},
    )
    assert imported.status_code == 200, imported.text
    assert (imported.json()["imported"], imported.json()["transfers_created"]) == (2, 2)
    raw_id = _archive(
        connection_id,
        [
            _bank(balance="-75", **{"balance-date": today().isoformat()}),
            _bank(id=savings_external, balance="50", **{"balance-date": today().isoformat()}),
        ],
    )

    initial = admin_client.get("/transactions", params={"account": PATH}).json()["items"]
    for row in initial:
        history = admin_client.get(f"/transactions/{row['id']}/history").json()
        assert history["created"]["source"] == "file_import"
        corrected = admin_client.patch(
            f"/transactions/{row['id']}", json={"payee": f"Edited {row['description']}"}
        )
        assert corrected.status_code == 200, corrected.text
        assert live_revision_id(row["id"]) != row["id"]

    for account, account_ref, expected_rows in ((account_id, PATH, 4), (savings_id, savings, 2)):
        page = admin_client.get("/transactions", params={"account": account_ref}).json()
        assert page["total"] == expected_rows
        assert {(row["clearing_status"], row["clearing_date"]) for row in page["items"]} == {
            (None, None)
        }
        bank = admin_client.get(f"/accounts/{account}").json()["bank_snapshot"]["comparison"]
        assert bank["not_cleared_count"] == bank["uncleared_count"] == 0
        assert all(
            Decimal(bank[field]) == 0
            for field in (
                "not_cleared_total",
                "uncleared_total",
                "difference",
                "unexplained_difference",
            )
        )
    for query in ({}, {"account": PATH}, {"account": savings}):
        unmatched = admin_client.get("/transactions", params={**query, "status": "unmatched"})
        assert unmatched.json()["total"] == 0, unmatched.json()["items"]

    older_expense = next(row["id"] for row in initial if Decimal(row["amount"]) == -10)
    split = admin_client.put(
        f"/transactions/{older_expense}/split",
        json={
            "lines": [
                {"category": "expenses.groceries", "amount": "-6"},
                {"category": f"[{savings}]", "amount": "-1"},
                {"category": f"[{savings}]", "amount": "-3"},
            ],
        },
    )
    assert split.status_code == 200, split.text
    check = admin_client.get("/transactions", params={"account": savings, "status": "unmatched"})
    (waiting,) = check.json()["items"]
    assert check.json()["total"] == 1
    assert waiting["id"] == older_expense
    assert (waiting["unmatched"], waiting["split_entry"]) == ("split_entry", "waiting")
    assert waiting["clearing_status"] is None
    comparison = admin_client.get(f"/accounts/{savings_id}").json()["bank_snapshot"]["comparison"]
    assert comparison["not_cleared_count"] == comparison["uncleared_count"] == 1
    assert Decimal(comparison["not_cleared_total"]) == Decimal("4.00")
    assert Decimal(comparison["uncleared_total"]) == Decimal("4.00")
    assert Decimal(comparison["cleared_balance"]) == Decimal("50.00")
    assert Decimal(comparison["unexplained_difference"]) == 0
    reconciliation = admin_client.get("/merges", params={"account": savings})
    assert reconciliation.status_code == 200, reconciliation.text
    (group,) = reconciliation.json()
    assert group["reconcile_count"] == 2
    first, second = group["entries"]
    assert all(e["no_counterpart"] for e in (first, second))
    split_id = split.json()["transaction_id"]
    assert all(e["transaction_id"] == split_id for e in (first, second))
    kept = admin_client.post(
        "/merges/keep", json={"entries": [{"transaction_id": split_id, "line": first["line"]}]}
    )
    assert kept.status_code == 200, kept.text
    comparison = admin_client.get(f"/accounts/{savings_id}").json()["bank_snapshot"]["comparison"]
    assert comparison["not_cleared_count"] == 1
    assert Decimal(comparison["not_cleared_total"]) == Decimal("3.00")
    assert Decimal(comparison["cleared_balance"]) == Decimal("51.00")
    assert Decimal(comparison["unexplained_difference"]) == Decimal("1.00")
    source = admin_client.get("/transactions", params={"account": PATH}).json()
    row = next(row for row in source["items"] if row["id"] == older_expense)
    assert row["unmatched"] is None
    assert row["clearing_status"] is None

    outgoing = next(row["id"] for row in initial if Decimal(row["amount"]) == -15)
    bank_row = _feed_transaction("15", core.Status.POSTED, raw_id, account=savings)
    linked = admin_client.post(
        "/matching/confirm-transfer", json={"outgoing_id": outgoing, "incoming_id": bank_row}
    )
    assert linked.status_code == 200, linked.text
    merged = linked.json()["merged_transaction_id"]
    for account, mark in ((PATH, None), (savings, "cleared")):
        page = admin_client.get("/transactions", params={"account": account}).json()
        row = next(row for row in page["items"] if row["id"] == merged)
        assert (row["clearing_status"], row["clearing_date"]) == (
            mark,
            today().isoformat() if mark else None,
        )


def test_bank_import_clears_through_a_correction(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    _, connection_id = connected
    raw_id = _archive(connection_id, [_bank()])
    fed_id = _feed_transaction("-15", core.Status.POSTED, raw_id)
    assert admin_client.get(f"/transactions/{fed_id}").json()["clearing_status"] == "cleared"
    update = admin_client.patch(
        f"/transactions/{fed_id}", json={"payee": "Corrected register description"}
    )
    assert update.status_code == 200, update.text
    updated = update.json()
    assert updated["id"] == fed_id
    assert live_revision_id(fed_id) != fed_id
    assert updated["clearing_status"] == "cleared"
    assert updated["clearing_date"] == today().isoformat()


@pytest.mark.parametrize("local_post", [False, True])
def test_transfer_sides_keep_their_bank_dates_and_states_after_unlink(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient, local_post: bool
) -> None:
    from purser.feed import importer

    account_id, connection_id = connected
    card = "liabilities.snapshot_card"
    other_id = "SYNTHETIC-CARD"
    with db.get_sessionmaker().begin() as session:
        card_account = ledger.create_account(
            session,
            name="Snapshot Card",
            type_="credit_card",
            path=card,
            connection_id=connection_id,
            external_id=other_id,
            actor_token_id=None,
        )
        card_id = card_account.id
        card_account.drift_basis_override = "posted_only"
    raw = _archive(connection_id, [_bank(), _bank(id=other_id, balance="0")])
    fed = _feed_transaction("-50", core.Status.POSTED, raw)
    corrected = admin_client.patch(f"/transactions/{fed}", json={"payee": "Corrected debit"})
    assert corrected.status_code == 200, corrected.text
    outgoing = corrected.json()["id"]
    pending_day = today() - timedelta(days=1)
    stamp = int(datetime.combine(pending_day, datetime.min.time(), UTC).timestamp())
    pending = {
        "id": "card-credit",
        "amount": "50",
        "description": "Synthetic card credit",
        "posted": 0,
        "transacted_at": stamp,
        "pending": True,
    }

    def import_card_report(transaction: dict[str, Any], balance: str) -> None:
        fetch_id = _archive(
            connection_id,
            [_bank(), _bank(id=other_id, balance=balance, transactions=[transaction])],
        )
        with db.get_sessionmaker().begin() as session:
            fetch = session.get(RawFetch, fetch_id)
            assert fetch is not None
            importer.import_fetch(session, fetch, window_start=pending_day)

    import_card_report(pending, "0")
    [pending_row] = admin_client.get("/transactions", params={"account": card}).json()["items"]
    incoming = pending_row["id"]
    if local_post:
        response = admin_client.post(f"/transactions/{incoming}/post")
        assert response.status_code == 200, response.text
    response = admin_client.post(
        "/matching/confirm-transfer", json={"outgoing_id": outgoing, "incoming_id": incoming}
    )
    assert response.status_code == 200, response.text
    merged = response.json()["merged_transaction_id"]
    for account, status in ((PATH, "cleared"), (card, "pending")):
        page = admin_client.get("/transactions", params={"account": account}).json()
        row = next(item for item in page["items"] if item["id"] == merged)
        assert row["clearing_status"] == status
        assert row["clearing_date"] == (today() if account == PATH else pending_day).isoformat()
    response = admin_client.post(f"/transactions/{merged}/unlink-transfer")
    assert response.status_code == 200, response.text
    marks = {}
    for row_id in response.json()["resurrected_ids"]:
        row = admin_client.get(f"/transactions/{row_id}").json()
        marks[row["account_path"]] = row["clearing_status"]
        expected_day = today() if row["account_path"] == PATH else pending_day
        assert row["clearing_date"] == expected_day.isoformat()
    assert marks == {PATH: "cleared", card: "pending"}
    summary = admin_client.get(f"/accounts/{account_id}").json()["bank_snapshot"]["comparison"]
    assert summary["not_cleared_count"] == 0
    card_comparison = admin_client.get(f"/accounts/{card_id}").json()["bank_snapshot"]["comparison"]
    assert card_comparison["not_cleared_count"] == 1
    assert Decimal(card_comparison["not_cleared_total"]) == Decimal("50")

    assert Decimal(card_comparison["unexplained_difference"]) == 0
    import_card_report({**pending, "pending": False, "posted": stamp}, "50")
    [cleared] = admin_client.get("/transactions", params={"account": card}).json()["items"]
    assert cleared["clearing_status"] == "cleared"
    assert cleared["clearing_date"] == pending_day.isoformat()
    card_comparison = admin_client.get(f"/accounts/{card_id}").json()["bank_snapshot"]["comparison"]
    assert card_comparison["not_cleared_count"] == 0
    assert Decimal(card_comparison["unexplained_difference"]) == 0


def test_account_snapshot_stays_on_one_committed_version(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from purser.feed import snapshot

    account_id, connection_id = connected
    raw_id = _archive(connection_id, [_bank()])
    _feed_transaction("100", core.Status.POSTED, raw_id)
    original = snapshot._report

    def report_then_sync(
        session: Any, account: Account, day: date
    ) -> tuple[snapshot.BankSnapshot, list[Any]]:
        report = original(session, account, day)
        monkeypatch.setattr(snapshot, "_report", original)
        next_id = _archive(connection_id, [_bank(balance="90")])
        _feed_transaction("-10", core.Status.POSTED, next_id)
        return report

    monkeypatch.setattr(snapshot, "_report", report_then_sync)
    for expected in ("100", "90"):
        report = admin_client.get(f"/accounts/{account_id}").json()["bank_snapshot"]
        assert Decimal(report["balance"]) == Decimal(expected)
        assert Decimal(report["comparison"]["purser_balance"]) == Decimal(expected)
        assert Decimal(report["comparison"]["difference"]) == 0


def test_register_search_keeps_its_text_when_another_read_refreshes_the_cache(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from purser.ledger import tx_read
    from purser.search import textcache

    _, connection_id = connected
    raw_id = _archive(connection_id, [_bank()])
    tx_id = _feed_transaction("-12", core.Status.PENDING, raw_id, description="Old ledger words")
    cache = textcache.warm()
    original = tx_read._status_clause

    refreshing = ThreadEvent()
    refreshed = ThreadEvent()

    def writer() -> None:
        updated = admin_client.patch(f"/transactions/{tx_id}", json={"payee": "New ledger words"})
        assert updated.status_code == 200, updated.text
        posted = admin_client.post(f"/transactions/{tx_id}/post")
        assert posted.status_code == 200, posted.text
        with db.get_sessionmaker()() as session:
            refreshing.set()
            cache.refresh(session)
        refreshed.set()

    try:
        with ThreadPoolExecutor(1) as pool:

            def change_then_refresh(*args: Any, **kwargs: Any) -> Any:
                monkeypatch.setattr(tx_read, "_status_clause", original)
                submitted.append(pool.submit(writer))
                assert refreshing.wait(timeout=10)
                assert not refreshed.is_set()
                return original(*args, **kwargs)

            submitted = []
            monkeypatch.setattr(tx_read, "_status_clause", change_then_refresh)
            page = admin_client.get(
                "/transactions", params={"account": PATH, "q": '"Old ledger words"'}
            )
            assert page.status_code == 200, page.text
            assert [(row["id"], row["status"]) for row in page.json()["items"]] == [
                (tx_id, "pending")
            ]
            submitted[0].result(timeout=10)
            assert refreshed.is_set()
    finally:
        textcache.reset()
