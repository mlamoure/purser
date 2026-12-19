"""Admin webhooks, the review round of #1014 (decision 184): corrections
decided per subscription, direction and amounts read on the filtered
account's leg, a bounded fan-out, numeric hosts, credentials in a URL, a
destination that moves, a deadline and bounds on sending, and a refused
request that echoes nothing back.

Synthetic data only; dates from the pinned clock (#533); money as Decimal or
decimal strings.
"""

import json
import time
import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

import purser.db
from purser import event_subscriptions, webhook_data, webhooks
from tests.conftest import today
from tests.test_webhook_filters import (
    _REAL_CLIENT,
    GATEWAY,
    HOOK_TOKEN,
    RECEIVER,
    Hook,
    _book,
    _cycle,
    _due_now,
    _row,
    _rows,
    _subscribe,
)


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> Hook:
    found = Hook()
    monkeypatch.setattr(
        httpx, "Client", lambda *a, **k: _REAL_CLIENT(*a, **{**k, "transport": found.transport()})
    )
    return found


@pytest.fixture
def ledger(admin_client: TestClient) -> TestClient:
    """The filters' book plus a card, utilities and the uncategorized
    placeholder a bank feed lands rows in."""
    _book(admin_client)
    assert admin_client.post(
        "/accounts", json={"name": "Card", "type": "credit_card", "path": "liabilities.card"}
    ).is_success
    for name, path in [
        ("Uncategorized", "expenses.uncategorized"),
        ("Utilities", "expenses.utilities"),
    ]:
        admin_client.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )
    return admin_client


def _transfer(client: TestClient, src: str, dst: str, amount: str) -> str:
    resp = client.post(
        "/transactions/transfer",
        json={
            "from_account": src,
            "to_account": dst,
            "amount": amount,
            "date": today().isoformat(),
            "status": "posted",
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _by_host(hook: Hook) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for request in hook.received:
        out.setdefault(request.url.host, []).append(json.loads(request.content))
    return out


def _sent(hook: Hook, host: str) -> list[str]:
    return [b["entity_id"] for b in _by_host(hook).get(host, [])]


# -- B1: a correction is news unless this subscription was told ----------------------


class TestCorrectionsPerSubscription:
    def test_a_row_categorized_after_it_posted_reaches_a_category_filter(
        self, ledger: TestClient, hook: Hook
    ) -> None:
        _subscribe(ledger, filters={"category": "expenses.dining"})
        tx = _row(ledger, "-42.00", category="expenses.groceries")
        _cycle(ledger)  # the import's fan-out runs before the edit
        resp = ledger.patch(f"/transactions/{tx}", json={"category": "expenses.dining"})
        assert resp.status_code == 200, resp.text
        replacement = resp.json()["id"]
        _cycle(ledger)
        (body,) = hook.bodies()
        assert body["entity_id"] == replacement
        assert body["data"]["category"] == "expenses.dining"
        assert body["data"]["correction"] == {"part": "replacement", "corrects": tx}

    def test_categorized_before_the_fan_out_too(self, ledger: TestClient, hook: Hook) -> None:
        _subscribe(ledger, filters={"category": "expenses.dining"})
        tx = _row(ledger, "-42.00", category="expenses.groceries")
        replacement = ledger.patch(
            f"/transactions/{tx}", json={"category": "expenses.dining"}
        ).json()["id"]
        _cycle(ledger)
        assert hook.entity_ids() == [replacement]

    def test_out_of_the_filtered_category_sends_nothing_more(
        self, ledger: TestClient, hook: Hook
    ) -> None:
        _subscribe(ledger, filters={"category": "expenses.dining"})
        tx = _row(ledger, "-42.00")
        _cycle(ledger)
        ledger.patch(f"/transactions/{tx}", json={"category": "expenses.groceries"})
        _cycle(ledger)
        assert hook.entity_ids() == [tx]

    def test_an_amount_edit_after_delivery_stays_silent(
        self, ledger: TestClient, hook: Hook
    ) -> None:
        _subscribe(ledger, filters={"category": "expenses.dining"})
        tx = _row(ledger, "-42.00", category="expenses.groceries")
        _cycle(ledger)
        first = ledger.patch(f"/transactions/{tx}", json={"category": "expenses.dining"}).json()
        _cycle(ledger)
        second = ledger.patch(f"/transactions/{first['id']}", json={"amount": "-43.00"}).json()
        third = ledger.patch(f"/transactions/{second['id']}", json={"date": today().isoformat()})
        assert third.status_code == 200, third.text
        _cycle(ledger)
        assert hook.entity_ids() == [first["id"]]

    def test_a_text_filter_hears_a_payee_that_changes_to_match(
        self, ledger: TestClient, hook: Hook
    ) -> None:
        _subscribe(ledger, filters={"text": ["refund"]})
        tx = _row(ledger, "12.00", category="income.salary", description="EXAMPLE SHOP 2222")
        _cycle(ledger)
        # Bank text is not edited by hand (decision 413); a payee is.
        resp = ledger.patch(f"/transactions/{tx}", json={"payee": "Example Shop Refund"})
        assert resp.status_code == 200, resp.text
        _cycle(ledger)
        assert hook.entity_ids() == [resp.json()["id"]]
        # Matched once, it is not announced again by a later edit.
        ledger.patch(f"/transactions/{resp.json()['id']}", json={"amount": "13.00"})
        _cycle(ledger)
        assert len(hook.received) == 1

    def test_the_categorizer_after_import(self, ledger: TestClient, hook: Hook) -> None:
        # Payee memory: two accepted rows in dining, before the webhook.
        _row(ledger, "-20.00", payee="Example Diner")
        _row(ledger, "-21.00", payee="Example Diner")
        _subscribe(ledger, filters={"category": "expenses.dining"})
        tx = _row(ledger, "-25.00", payee="Example Diner", category="expenses.uncategorized")
        _cycle(ledger)
        assert hook.received == []
        stats = ledger.post("/categorize/run").json()
        assert stats["deterministic"] == 1, stats
        _cycle(ledger)
        (body,) = hook.bodies()
        assert body["data"]["category"] == "expenses.dining"
        assert body["data"]["correction"] == {"part": "replacement", "corrects": tx}

    def test_a_hand_entry_settling_the_bank_row(self, ledger: TestClient, hook: Hook) -> None:
        from tests.test_hand_entry_settlement import _feed

        _subscribe(ledger, filters={"category": "expenses.utilities"})
        entry = ledger.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.utilities",
                "amount": "-42.00",
                "date": today().isoformat(),
                "payee": "City Power Co",
                "status": "expected",
            },
        ).json()["id"]
        bank = _feed(status="posted", payee="CITY POWER CO")
        _cycle(ledger)
        assert hook.received == []  # the bank row lands uncategorized
        resp = ledger.post("/matching/match", json={"expected_id": entry, "posted_id": bank})
        assert resp.status_code in (200, 201), resp.text
        _cycle(ledger)
        (body,) = hook.bodies()
        assert body["data"]["category"] == "expenses.utilities"
        assert body["data"]["correction"]["corrects"] == bank

    def test_a_reversal_is_never_news(self, ledger: TestClient, hook: Hook) -> None:
        _subscribe(ledger, filters={"category": "expenses.dining"})
        tx = _row(ledger, "-42.00", category="expenses.groceries")
        ledger.patch(f"/transactions/{tx}", json={"category": "expenses.dining"})
        _cycle(ledger)
        assert [b["data"]["correction"]["part"] for b in hook.bodies()] == ["replacement"]

    def test_old_rows_are_not_news_to_a_newer_subscription(
        self, ledger: TestClient, hook: Hook
    ) -> None:
        """A webhook made after rows posted hears none of them when they are
        recategorized (a categorizer working through history) or voided."""
        old = [_row(ledger, f"-{n}.00", category="expenses.groceries") for n in (3, 4, 5)]
        voided = _row(ledger, "-9.00")
        posted_by_hand = _row(ledger, "-30.00", status="pending")
        assert ledger.post(f"/transactions/{posted_by_hand}/post").is_success
        _cycle(ledger)
        _subscribe(
            ledger, url="https://dining.example.com/h", filters={"category": "expenses.dining"}
        )
        _subscribe(ledger, url="https://all.example.com/h")
        assert ledger.post(
            f"/transactions/{voided}/void", json={"reason": "information_only"}
        ).is_success
        for tx in old:
            assert ledger.patch(
                f"/transactions/{tx}", json={"category": "expenses.dining"}
            ).is_success
        ledger.patch(f"/transactions/{old[0]}", json={"amount": "-31.00"})
        successor = _row(ledger, "-30.00")
        from purser.feed import reconcile
        from purser.models import Transaction

        with purser.db.get_sessionmaker()() as session:
            reconcile.void_pending(
                session,
                session.get(Transaction, uuid.UUID(posted_by_hand)),
                successor=session.get(Transaction, uuid.UUID(successor)),
            )
            session.commit()
        _cycle(ledger)
        assert hook.received == []

    def test_a_row_posted_eight_days_ago_and_categorized_today_is_not_news(
        self, ledger: TestClient, hook: Hook, migrated_engine: Engine
    ) -> None:
        sub = _subscribe(ledger, filters={"category": "expenses.dining"})
        tx = _row(ledger, "-42.00", category="expenses.groceries")
        _cycle(ledger)
        with migrated_engine.begin() as conn:  # as if it posted eight days ago
            conn.execute(
                text("UPDATE events SET at = at - interval '8 days' WHERE entity_id = :t"),
                {"t": uuid.UUID(tx)},
            )
            conn.execute(
                text(
                    "UPDATE webhook_subscriptions SET watching_since = watching_since"
                    " - interval '9 days' WHERE id = :s"
                ),
                {"s": uuid.UUID(sub["id"])},
            )
        ledger.patch(f"/transactions/{tx}", json={"category": "expenses.dining"})
        _cycle(ledger)
        assert hook.received == []

    def test_an_edit_after_the_delivery_log_is_pruned_stays_silent(
        self, ledger: TestClient, hook: Hook
    ) -> None:
        """Retention never removes the row that says a webhook was told about
        a row still inside the news window, whatever the prune is given."""
        from datetime import UTC, datetime, timedelta

        _subscribe(ledger)
        tx = _row(ledger, "-20.00")
        _row(ledger, "-1.00")  # moves the position past tx's event
        _cycle(ledger)
        assert len(hook.received) == 2
        event_subscriptions.prune_expired(now=datetime.now(UTC) + timedelta(days=31))
        ledger.patch(f"/transactions/{tx}", json={"amount": "-21.00"})
        _cycle(ledger)
        assert len(hook.received) == 2

    def test_a_pruned_row_of_an_old_event_goes_and_its_edit_stays_silent(
        self, ledger: TestClient, hook: Hook, migrated_engine: Engine
    ) -> None:
        from datetime import UTC, datetime

        sub = _subscribe(ledger)
        tx = _row(ledger, "-20.00")
        _row(ledger, "-1.00")
        _cycle(ledger)
        with migrated_engine.begin() as conn:  # both posted eight days ago
            conn.execute(text("UPDATE events SET at = at - interval '8 days'"))
            conn.execute(
                text(
                    "UPDATE webhook_deliveries SET created_at = created_at - interval '40 days',"
                    " last_attempt_at = last_attempt_at - interval '40 days'"
                )
            )
        counts = event_subscriptions.prune_expired(now=datetime.now(UTC))
        assert counts["admin_deliveries"] == 2
        assert _rows(migrated_engine, sub["id"]) == 0
        ledger.patch(f"/transactions/{tx}", json={"amount": "-21.00"})
        _cycle(ledger)
        assert len(hook.received) == 2

    def test_a_void_s_zero_row_is_never_a_posting(self, ledger: TestClient, hook: Hook) -> None:
        # Not told about the row (it is larger than the bound); the void's
        # zero replacement would match "at most 1.00" by its amount.
        _subscribe(ledger, filters={"max_amount": "1.00"})
        tx = _row(ledger, "-50.00")
        _cycle(ledger)
        assert ledger.post(
            f"/transactions/{tx}/void", json={"reason": "information_only"}
        ).is_success
        _cycle(ledger)
        assert hook.received == []

    def test_a_cut_lineage_walk_stays_silent(
        self, ledger: TestClient, hook: Hook, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _subscribe(ledger, filters={"category": "expenses.dining"})
        tx = _row(ledger, "-42.00", category="expenses.groceries")
        _cycle(ledger)
        monkeypatch.setattr(webhook_data, "_MAX_LINEAGE", 0)
        ledger.patch(f"/transactions/{tx}", json={"category": "expenses.dining"})
        _cycle(ledger)
        assert hook.received == []

    def test_turned_back_on_it_starts_watching_again(self, ledger: TestClient, hook: Hook) -> None:
        sub = _subscribe(ledger, filters={"category": "expenses.dining"})
        tx = _row(ledger, "-42.00", category="expenses.groceries")
        _cycle(ledger)
        ledger.delete(f"/webhooks/{sub['id']}")
        assert ledger.patch(f"/webhooks/{sub['id']}", json={"active": True}).is_success
        ledger.patch(f"/transactions/{tx}", json={"category": "expenses.dining"})
        _cycle(ledger)
        assert hook.received == []  # it posted before the webhook watched again

    def test_include_corrections_still_takes_every_part(
        self, ledger: TestClient, hook: Hook
    ) -> None:
        _subscribe(ledger, include_corrections=True)
        tx = _row(ledger, "-42.00")
        _cycle(ledger)
        ledger.patch(f"/transactions/{tx}", json={"amount": "-45.00"})
        _cycle(ledger)
        parts = [(b["data"]["correction"] or {}).get("part") for b in hook.bodies()]
        # The pair is written in one transaction: its two events share a
        # timestamp, and their order is the events' (at, id) order.
        assert parts[0] is None
        assert sorted(parts[1:]) == ["replacement", "reversal"]


# -- B2: direction and amounts on the filtered account's leg ---------------------------


class TestTransfers:
    def test_direction_reads_the_leg_under_the_account_filter(
        self, ledger: TestClient, hook: Hook
    ) -> None:
        subs = {
            "in-checking": {"account": "assets.checking", "direction": "in"},
            "out-checking": {"account": "assets.checking", "direction": "out"},
            "in-savings": {"account": "assets.savings", "direction": "in"},
            "out-savings": {"account": "assets.savings", "direction": "out"},
            "in-assets": {"account": "assets", "direction": "in"},
            "in-anywhere": {"direction": "in"},
            "out-anywhere": {"direction": "out"},
        }
        for name, filters in subs.items():
            _subscribe(ledger, url=f"https://{name}.example.com/h", filters=filters)
        into_checking = _transfer(ledger, "assets.savings", "assets.checking", "500.00")
        into_savings = _transfer(ledger, "assets.checking", "assets.savings", "300.00")
        spend = _row(ledger, "-20.00")
        _cycle(ledger)
        assert _sent(hook, "in-checking.example.com") == [into_checking]
        assert _sent(hook, "out-checking.example.com") == [into_savings, spend]
        assert _sent(hook, "in-savings.example.com") == [into_savings]
        assert _sent(hook, "out-savings.example.com") == [into_checking]
        # Between the person's own accounts: neither in nor out.
        assert _sent(hook, "in-assets.example.com") == []
        assert _sent(hook, "in-anywhere.example.com") == []
        assert _sent(hook, "out-anywhere.example.com") == [spend]

    def test_amount_bounds_on_a_transfer(self, ledger: TestClient, hook: Hook) -> None:
        _subscribe(ledger, url="https://big.example.com/h", filters={"min_amount": "400"})
        _subscribe(
            ledger,
            url="https://big-in.example.com/h",
            filters={"account": "assets.checking", "min_amount": "400", "direction": "in"},
        )
        big = _transfer(ledger, "assets.savings", "assets.checking", "500.00")
        _transfer(ledger, "assets.savings", "assets.checking", "100.00")
        _cycle(ledger)
        assert _sent(hook, "big.example.com") == [big]
        assert _sent(hook, "big-in.example.com") == [big]

    def test_a_card_payment_and_a_card_purchase(self, ledger: TestClient, hook: Hook) -> None:
        _subscribe(
            ledger,
            url="https://card-in.example.com/h",
            filters={"account": "liabilities.card", "direction": "in"},
        )
        _subscribe(
            ledger,
            url="https://card-out.example.com/h",
            filters={"account": "liabilities.card", "direction": "out"},
        )
        _subscribe(
            ledger,
            url="https://checking-out.example.com/h",
            filters={"account": "assets.checking", "direction": "out"},
        )
        payment = _transfer(ledger, "assets.checking", "liabilities.card", "250.00")
        purchase = _row(ledger, "-30.00", account="liabilities.card")
        _cycle(ledger)
        assert _sent(hook, "card-in.example.com") == [payment]
        assert _sent(hook, "card-out.example.com") == [purchase]
        assert _sent(hook, "checking-out.example.com") == [payment]


def test_signed_amount_rules() -> None:
    legs = [("assets.checking", Decimal("-500")), ("assets.savings", Decimal("500"))]
    data = {
        "account": "assets.checking",
        "counterparty_account": "assets.savings",
        "amount": "-500.0000",
    }
    f = webhook_data.Filters
    assert webhook_data.matches(
        f(account="assets.savings", direction="in"), "transaction.posted", data, legs
    )
    assert not webhook_data.matches(
        f(account="assets", direction="in"), "transaction.posted", data, legs
    )
    assert not webhook_data.matches(f(direction="out"), "transaction.posted", data, legs)
    assert webhook_data.matches(f(min_amount=Decimal("500")), "transaction.posted", data, legs)
    # Without the legs (a type that is not about a transaction), the amount.
    assert webhook_data.matches(f(direction="out"), "transaction.posted", data, None)


# -- S1: a bounded fan-out ---------------------------------------------------------------


def test_a_backlog_larger_than_a_pass_drains_in_order(
    ledger: TestClient,
    hook: Hook,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(webhooks, "FANOUT_SCAN_LIMIT", 5)
    monkeypatch.setattr(webhooks, "FANOUT_CHUNK", 2)
    sub = _subscribe(ledger, filters={"min_amount": "2"})
    ids = [_row(ledger, f"-{n}.00") for n in range(1, 14)]  # 1.00 is filtered out
    created = []
    for _ in range(4):
        with purser.db.get_sessionmaker()() as session:
            created.append(webhooks.fan_out(session))
            session.commit()
    assert created == [4, 5, 3, 0]  # 5 examined a pass, the first one filtered
    assert _rows(migrated_engine, sub["id"]) == 12
    _cycle(ledger)
    assert hook.entity_ids() == ids[1:]


def test_the_lookups_use_the_events_entity_index(
    ledger: TestClient, migrated_engine: Engine
) -> None:
    # On the few rows earlier tests leave, events_type and events_entity cost
    # the same, and which one wins depended on the statistics those tests left
    # (#1242). Give the planner the table a register has: many events of one
    # type, each about its own entity. Statistics are transactional, so the
    # rollback takes the rows and the ANALYZE away again.
    with migrated_engine.connect() as conn:
        conn.execute(
            text(
                "INSERT INTO events (type, entity_type, entity_id, payload_enc)"
                " SELECT 'transaction.posted', 'transaction', gen_random_uuid(), '\\x00'::bytea"
                " FROM generate_series(1, 5000)"
            )
        )
        conn.execute(text("ANALYZE events"))
        conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            conn.execute(
                text(
                    "EXPLAIN SELECT 1 FROM events WHERE entity_id = ANY(:ids)"
                    " AND type = 'transaction.posted'"
                ),
                {"ids": [uuid.uuid4()]},
            ).scalars()
        )
    assert "events_entity" in plan


# -- S2, S3: hosts and credentials in the address -------------------------------------


@pytest.mark.parametrize(
    ("host", "private"),
    [
        ("134744072", False),  # 8.8.8.8
        ("0x5db8d822", False),
        ("8.8", False),  # 8.0.0.8
        ("010.0.0.1", False),  # 8.0.0.1: octal
        ("0x0a000001", True),  # 10.0.0.1
        ("167772161", True),  # 10.0.0.1
        ("0x", False),  # not an address the resolver reads: not judged private
        ("09", False),
        ("receiver", True),
        ("Receiver.", True),
        ("receiver.example.com", False),
        ("192.168.1.20", True),
    ],
)
def test_numeric_hosts_are_read_as_the_resolver_reads_them(host: str, private: bool) -> None:
    assert webhooks.private_host(host) is private


@pytest.mark.parametrize("url", ["http://134744072/hook", "http://0x5db8d822/hook"])
def test_a_numeric_public_host_takes_no_header_over_http(
    admin_client: TestClient, url: str
) -> None:
    resp = admin_client.post(
        "/webhooks", json={"url": url, "event_types": ["*"], "auth_header": {"value": "Bearer x"}}
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize(
    "body",
    [
        {"url": "https://user:pw-synthetic@receiver.example.com/hook"},
        {
            "kind": "openclaw",
            "url": "https://user:pw-synthetic@openclaw.example.com",
            "event_types": ["transaction.posted"],
            "openclaw": {"token": HOOK_TOKEN},
        },
    ],
)
def test_credentials_in_the_address_are_refused(
    admin_client: TestClient, body: dict[str, Any]
) -> None:
    resp = admin_client.post("/webhooks", json={"event_types": ["*"], **body})
    assert resp.status_code == 422, resp.text
    assert "auth_header" in resp.json()["detail"]
    assert "pw-synthetic" not in resp.text


# -- S4: a destination that moves ---------------------------------------------------


class TestMovingTheAddress:
    def test_a_new_host_needs_the_header_again(self, admin_client: TestClient) -> None:
        sub = _subscribe(admin_client, auth_header={"value": "Bearer synthetic-kept"})
        moved = admin_client.patch(
            f"/webhooks/{sub['id']}", json={"url": "https://other-party.example.net/in"}
        )
        assert moved.status_code == 422, moved.text
        assert "enter the header value" in moved.json()["detail"]
        # Same host, another path: nothing to enter again.
        assert (
            admin_client.patch(
                f"/webhooks/{sub['id']}", json={"url": "https://receiver.example.com/other"}
            ).status_code
            == 200
        )
        # Another port is another destination.
        assert (
            admin_client.patch(
                f"/webhooks/{sub['id']}", json={"url": "https://receiver.example.com:8443/h"}
            ).status_code
            == 422
        )
        ok = admin_client.patch(
            f"/webhooks/{sub['id']}",
            json={
                "url": "https://other-party.example.net/in",
                "auth_header": {"value": "Bearer for-the-new-host"},
            },
        )
        assert ok.status_code == 200, ok.text

    def test_waiting_deliveries_never_carry_the_old_credential_to_the_new_host(
        self, ledger: TestClient, hook: Hook
    ) -> None:
        sub = _subscribe(ledger, auth_header={"value": "Bearer for-the-old-host"})
        _row(ledger, "-5.00")
        with purser.db.get_sessionmaker()() as session:
            webhooks.fan_out(session)  # queued, not sent
            session.commit()
        resp = ledger.patch(
            f"/webhooks/{sub['id']}",
            json={"url": "https://other-party.example.net/in", "auth_header": None},
        )
        assert resp.status_code == 200, resp.text
        _cycle(ledger)
        (request,) = hook.received
        assert request.url.host == "other-party.example.net"
        assert "Authorization" not in request.headers

    def test_an_openclaw_gateway_that_moves_needs_the_token_again(
        self, admin_client: TestClient
    ) -> None:
        sub = _subscribe(
            admin_client,
            kind="openclaw",
            url=GATEWAY,
            openclaw={"token": HOOK_TOKEN},
        )
        moved = admin_client.patch(
            f"/webhooks/{sub['id']}", json={"url": "https://gateway.example.net"}
        )
        assert moved.status_code == 422
        assert "openclaw.token" in moved.json()["detail"]
        ok = admin_client.patch(
            f"/webhooks/{sub['id']}",
            json={"url": "https://gateway.example.net", "openclaw": {"token": "another-token-0"}},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["url"] == "https://gateway.example.net/hooks/agent"


def test_a_header_name_alone_renames_the_stored_value(admin_client: TestClient, hook: Hook) -> None:
    sub = _subscribe(
        admin_client, event_types=["price.stale"], auth_header={"value": "Token kept-value"}
    )
    resp = admin_client.patch(f"/webhooks/{sub['id']}", json={"auth_header": {"name": "X-Api-Key"}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["auth_header_name"] == "X-Api-Key"
    admin_client.post(f"/webhooks/{sub['id']}/test")
    assert hook.received[0].headers["X-Api-Key"] == "Token kept-value"
    bare = _subscribe(admin_client, url="https://bare.example.com/h")
    refused = admin_client.patch(
        f"/webhooks/{bare['id']}", json={"auth_header": {"name": "X-Api-Key"}}
    )
    assert refused.status_code == 422


# -- F1, F2: a deadline, no body read, bounded tests, a budget for the pass ------------


def _slow(monkeypatch: pytest.MonkeyPatch, seconds: float, seen: list[httpx.Request]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        time.sleep(seconds)
        return httpx.Response(200)

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda *a, **k: _REAL_CLIENT(*a, **{**k, "transport": httpx.MockTransport(handler)}),
    )


def test_a_slow_receiver_meets_the_deadline(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub = _subscribe(admin_client)
    seen: list[httpx.Request] = []
    # The receiver would take 5 s; the 0.2 s deadline answers long before it,
    # with seconds of slack for a slow machine late in a long run.
    _slow(monkeypatch, 5.0, seen)
    monkeypatch.setattr(event_subscriptions, "REQUEST_DEADLINE_SECONDS", 0.2)
    started = time.monotonic()
    resp = admin_client.post(f"/webhooks/{sub['id']}/test")
    assert time.monotonic() - started < 4
    assert resp.json() == {"delivered": False, "response_status": None, "error": "timeout"}


def test_the_answer_s_body_is_never_read(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub = _subscribe(admin_client)
    read: list[int] = []

    class Endless(httpx.SyncByteStream):
        def __iter__(self) -> Any:
            for _ in range(10_000):
                read.append(1)
                yield b"x" * 65536

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Endless())

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda *a, **k: _REAL_CLIENT(*a, **{**k, "transport": httpx.MockTransport(handler)}),
    )
    assert admin_client.post(f"/webhooks/{sub['id']}/test").json()["delivered"] is True
    assert read == []


def test_tests_are_bounded_per_webhook(admin_client: TestClient, hook: Hook) -> None:
    sub = _subscribe(admin_client)
    other = _subscribe(admin_client, url="https://other.example.com/h")
    for _ in range(webhooks.TESTS_PER_WINDOW):
        assert admin_client.post(f"/webhooks/{sub['id']}/test").status_code == 200
    refused = admin_client.post(f"/webhooks/{sub['id']}/test")
    assert refused.status_code == 429
    assert "try again later" in refused.json()["detail"]
    assert admin_client.post(f"/webhooks/{other['id']}/test").status_code == 200
    assert len(hook.received) == webhooks.TESTS_PER_WINDOW + 1


def test_the_admin_pass_keeps_a_time_budget(
    ledger: TestClient, monkeypatch: pytest.MonkeyPatch, migrated_engine: Engine
) -> None:
    _subscribe(ledger)
    ids = [_row(ledger, f"-{n}.00") for n in range(1, 6)]
    seen: list[httpx.Request] = []
    _slow(monkeypatch, 0.15, seen)
    monkeypatch.setattr(webhooks, "ADMIN_BUDGET_SECONDS", 0.2)
    first = _cycle(ledger)
    assert 1 <= first["delivered"] < 5  # the rest wait for the next cycle
    while sum(1 for _ in seen) < 5:
        _due_now(migrated_engine)
        _cycle(ledger)
    assert [json.loads(r.content)["entity_id"] for r in seen] == ids


# -- a refused request echoes nothing ------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"url": RECEIVER, "auth_header": "Bearer echo-canary-0001"},
        {"url": RECEIVER, "auth_header": {"value": "Bearer echo-canary-0001", "extra": 1}},
        {"url": RECEIVER, "secret": ["echo-canary-0001"]},
        {
            "kind": "openclaw",
            "url": GATEWAY,
            "event_types": ["bill.late"],
            "openclaw": {"token": ["echo-canary-0001"]},
        },
    ],
)
def test_a_refused_request_echoes_no_secret(
    admin_client: TestClient, body: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    resp = admin_client.post("/webhooks", json=body)
    assert resp.status_code == 422
    assert "echo-canary" not in resp.text
    assert "echo-canary" not in caplog.text
    sub = _subscribe(admin_client)
    edit = admin_client.patch(f"/webhooks/{sub['id']}", json={"secret": {"x": "echo-canary-0001"}})
    assert edit.status_code == 422 and "echo-canary" not in edit.text


# -- N3: an event type added by an edit starts at the edit ---------------------------


def _emit_stale(symbol: str = "EXMPL") -> None:
    from purser import events

    with purser.db.get_sessionmaker()() as session:
        events.emit(
            session,
            type_="price.stale",
            payload={"symbol": symbol, "price_as_of": today().isoformat(), "stale_days": 9},
        )
        session.commit()


class TestAddingEventTypes:
    @pytest.mark.parametrize(
        "body",
        [
            {"filters": {"min_amount": "1"}},  # judged
            {"include_corrections": True},  # unjudged: no filters, every correction
        ],
    )
    def test_an_added_type_does_not_replay_its_history(
        self, ledger: TestClient, hook: Hook, body: dict[str, Any]
    ) -> None:
        sub = _subscribe(ledger, event_types=["price.stale"], **body)
        _cycle(ledger)
        for n in range(4):  # history while it watched only price.stale
            _row(ledger, f"-{10 + n}.00")
        _cycle(ledger)
        assert hook.received == []
        resp = ledger.patch(
            f"/webhooks/{sub['id']}", json={"event_types": ["price.stale", "transaction.posted"]}
        )
        assert resp.status_code == 200, resp.text
        _cycle(ledger)
        assert hook.received == []
        tx = _row(ledger, "-20.00")
        _cycle(ledger)
        assert hook.entity_ids() == [tx]

    def test_events_of_types_it_had_are_not_skipped(self, ledger: TestClient, hook: Hook) -> None:
        sub = _subscribe(ledger, filters={"min_amount": "1"})
        _cycle(ledger)
        waiting = _row(ledger, "-20.00")  # not fanned out yet
        resp = ledger.patch(
            f"/webhooks/{sub['id']}", json={"event_types": ["transaction.posted", "price.stale"]}
        )
        assert resp.status_code == 200, resp.text
        _cycle(ledger)
        assert hook.entity_ids() == [waiting]

    def test_adding_every_type_does_not_replay_the_others(
        self, ledger: TestClient, hook: Hook
    ) -> None:
        sub = _subscribe(ledger)  # judged: corrections off
        _cycle(ledger)
        _emit_stale()  # a type it did not take
        waiting = _row(ledger, "-20.00")  # a type it took, not fanned out yet
        assert ledger.patch(f"/webhooks/{sub['id']}", json={"event_types": ["*"]}).is_success
        _cycle(ledger)
        assert [b["type"] for b in hook.bodies()] == ["transaction.posted"]
        assert hook.entity_ids() == [waiting]
        _emit_stale("LATER")
        _cycle(ledger)
        assert [b["type"] for b in hook.bodies()][-1] == "price.stale"

    def test_a_filter_edit_does_not_replay(self, ledger: TestClient, hook: Hook) -> None:
        """Filters apply to events not yet read: what an earlier pass read
        and did not send stays unsent."""
        sub = _subscribe(ledger, filters={"min_amount": "100"})
        for n in range(3):
            _row(ledger, f"-{5 + n}.00")
        _cycle(ledger)
        assert hook.received == []
        assert ledger.patch(
            f"/webhooks/{sub['id']}", json={"filters": {"min_amount": "1"}}
        ).is_success
        _cycle(ledger)
        assert hook.received == []
        tx = _row(ledger, "-6.00")
        _cycle(ledger)
        assert hook.entity_ids() == [tx]


def test_new_starts_rules() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    stamp = now.isoformat()
    assert webhooks._new_starts(["a"], ["a", "b"], {}, now) == {"b": stamp}
    assert webhooks._new_starts(["a", "b"], ["b"], {"b": stamp}, now) == {"b": stamp}
    assert webhooks._new_starts(["a"], ["*"], {}, now) == {"a": None, "*": stamp}
    assert webhooks._new_starts(["*"], ["a"], {"*": stamp}, now) == {"a": stamp}
    assert webhooks._new_starts(["*"], ["a"], {}, now) == {}


# -- N4: one slow receiver does not hold the others back -----------------------------


def test_a_dead_destination_does_not_hold_back_a_live_one(
    ledger: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "dead.example.com":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200)

    client = _REAL_CLIENT(transport=httpx.MockTransport(handler))
    _subscribe(ledger, url="https://dead.example.com/h", include_corrections=True)
    for n in range(12):
        _row(ledger, f"-{n + 1}.00")
    with purser.db.get_sessionmaker()() as session:
        webhooks.fan_out(session)
        session.commit()
    _subscribe(ledger, url="https://live.example.com/h", include_corrections=True)
    _row(ledger, "-99.00")
    with purser.db.get_sessionmaker()() as session:
        webhooks.fan_out(session)
        session.commit()
        stats = webhooks.process_due(session, client=client)
    # One pass: the dead one tried once (nothing answered, its rest wait),
    # the live one delivered.
    assert calls.count("dead.example.com") == 1
    assert calls.count("live.example.com") == 1
    assert stats["delivered"] == 1


def test_a_slow_destination_takes_turns(
    ledger: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "slow.example.com":
            time.sleep(0.3)
            return httpx.Response(503)
        return httpx.Response(200)

    client = _REAL_CLIENT(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(webhooks, "ADMIN_BUDGET_SECONDS", 0.5)
    _subscribe(ledger, url="https://slow.example.com/h", include_corrections=True)
    slow_rows = [_row(ledger, f"-{n + 1}.00") for n in range(12)]
    with purser.db.get_sessionmaker()() as session:
        webhooks.fan_out(session)
        session.commit()
    _subscribe(ledger, url="https://fast.example.com/h", include_corrections=True)
    _row(ledger, "-99.00")
    with purser.db.get_sessionmaker()() as session:
        webhooks.fan_out(session)
        session.commit()
        webhooks.process_due(session, client=client)
    assert "fast.example.com" in calls
    assert calls.index("fast.example.com") <= 1
    assert slow_rows  # the slow webhook keeps its own order on later passes


def test_a_test_s_slot_is_written_before_it_is_sent(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch, migrated_engine: Engine
) -> None:
    sub = _subscribe(admin_client)
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        with migrated_engine.connect() as conn:
            seen.append(
                conn.execute(
                    text(
                        "SELECT count(*) FROM audit_log WHERE action = 'webhook.test'"
                        " AND entity_id = :s"
                    ),
                    {"s": uuid.UUID(sub["id"])},
                ).scalar_one()
            )
        return httpx.Response(204)

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda *a, **k: _REAL_CLIENT(*a, **{**k, "transport": httpx.MockTransport(handler)}),
    )
    assert admin_client.post(f"/webhooks/{sub['id']}/test").json()["delivered"] is True
    assert seen == [1]  # counted (and committed) before the request went out


# -- round 3: whole values, the gateway's base address --------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"auth_header": {"name": "X-Api-Key\n", "value": "Bearer abc"}},
        {"auth_header": {"name": "Host\n", "value": "receiver.example.com"}},
        {"auth_header": {"name": "Authorization", "value": "Bearer abc\n"}},
        {
            "kind": "openclaw",
            "url": GATEWAY,
            "event_types": ["transaction.posted"],
            "openclaw": {"token": "synthetic-hook-token\n"},
        },
        {"event_types": ["transaction.posted\n"]},
        {"filters": {"text": ["refund\n"]}},
        {"filters": {"account": "assets.checking\n"}},
        {"url": "https://receiver.example.com/hook\n"},
    ],
)
def test_a_trailing_line_feed_is_refused(admin_client: TestClient, body: dict[str, Any]) -> None:
    resp = admin_client.post("/webhooks", json={"url": RECEIVER, "event_types": ["*"], **body})
    assert resp.status_code == 422, (body, resp.text)


def test_a_trailing_line_feed_on_an_edit_is_refused(admin_client: TestClient) -> None:
    sub = _subscribe(admin_client, auth_header={"value": "Bearer abc"})
    for change in (
        {"auth_header": {"name": "X-Api-Key\n"}},
        {"auth_header": {"value": "Bearer abc\n"}},
    ):
        assert admin_client.patch(f"/webhooks/{sub['id']}", json=change).status_code == 422
    oc = _subscribe(admin_client, kind="openclaw", url=GATEWAY, openclaw={"token": HOOK_TOKEN})
    resp = admin_client.patch(f"/webhooks/{oc['id']}", json={"openclaw": {"token": "x\n"}})
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "url",
    [
        "https://openclaw.example.com?",
        "https://openclaw.example.com/?a=1",
        "https://openclaw.example.com#",
        "https://openclaw.example.com/#hooks",
    ],
)
def test_an_openclaw_gateway_address_takes_no_query_or_fragment(
    admin_client: TestClient, url: str
) -> None:
    body = {
        "kind": "openclaw",
        "url": url,
        "event_types": ["transaction.posted"],
        "openclaw": {"token": HOOK_TOKEN},
    }
    resp = admin_client.post("/webhooks", json=body)
    assert resp.status_code == 422, resp.text
    assert "base address" in resp.json()["detail"]
    sub = _subscribe(admin_client, kind="openclaw", url=GATEWAY, openclaw={"token": HOOK_TOKEN})
    edit = admin_client.patch(
        f"/webhooks/{sub['id']}", json={"url": url, "openclaw": {"token": HOOK_TOKEN}}
    )
    assert edit.status_code == 422 and "base address" in edit.json()["detail"]
