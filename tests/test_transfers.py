"""Deterministic transfer auto-link + absorption (DESIGN §5, issue #108).

The name signal promotes amount+window candidate pairs to automatic merges;
absorption claims late-arriving counterparts of existing transfers. Every
auto action is evented, audited with a NULL (system) actor, and leaves the
originals' content hashes in place so re-imports stay no-ops.
"""

import base64
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from threading import Event
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from purser import crypto, transaction_identity
from purser.core import matching as core_matching
from tests.conftest import ADMIN_SETUP
from tests.revision_rows import live_revision_id

RealHttpxClient = httpx.Client
SETUP_TOKEN = base64.b64encode(b"https://bridge.example.com/simplefin/claim/TEST123").decode()
ACCESS_URL = "https://user:secret@bridge.example.com/simplefin"


def _epoch(day: int) -> int:
    return int(datetime(2026, 6, day, tzinfo=UTC).timestamp())


def two_account_payload(
    checking_txns: list[dict[str, Any]], savings_txns: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "errors": [],
        "accounts": [
            {
                "id": "chk-1",
                "name": "Checking",
                "currency": "USD",
                "balance": "1000.00",
                "org": {"name": "Demo Bank"},
                "transactions": checking_txns,
            },
            {
                "id": "sav-1",
                "name": "Savings",
                "currency": "USD",
                "balance": "5000.00",
                "org": {"name": "Demo Bank"},
                "transactions": savings_txns,
            },
        ],
    }


class Harness:
    """FeedHarness (tests/test_feed.py) specialized for two-account payloads."""

    def __init__(self, client: TestClient, monkeypatch: pytest.MonkeyPatch):
        self.client = client
        self.monkeypatch = monkeypatch
        assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201

    def use_payload(self, payload: dict[str, Any]) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/claim/TEST123"):
                return httpx.Response(200, text=ACCESS_URL)
            if request.url.path.endswith("/accounts"):
                return httpx.Response(200, json=payload)
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)

        def patched_client(*args: object, **kwargs: object) -> httpx.Client:
            kwargs["transport"] = transport
            return RealHttpxClient(*args, **kwargs)  # type: ignore[arg-type]

        self.monkeypatch.setattr(httpx, "Client", patched_client)

    def connect_and_map_both(self) -> str:
        resp = self.client.post("/connections", json={"setup_token": SETUP_TOKEN})
        assert resp.status_code == 201, resp.text
        connection_id = resp.json()["id"]
        assert self.client.post(f"/connections/{connection_id}/sync").status_code == 200
        for external_id, path in (("chk-1", "assets.checking"), ("sav-1", "assets.savings")):
            resp = self.client.post(
                f"/connections/{connection_id}/map",
                json={
                    "external_id": external_id,
                    "create": {"name": external_id, "type": "checking", "path": path},
                },
            )
            assert resp.status_code == 200, resp.text
        return connection_id

    def sync(self, connection_id: str) -> dict[str, Any]:
        resp = self.client.post(f"/connections/{connection_id}/sync")
        assert resp.status_code == 200, resp.text
        return resp.json()


@pytest.fixture
def harness(clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(client, monkeypatch)


def _event_count(engine: Engine, type_: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT COUNT(*) FROM events WHERE type = :t"), {"t": type_}
            ).scalar_one()
        )


class TestSignal:
    def test_keyword_tokens_hit(self) -> None:
        for token_text in ("TRANSFER TO SAVINGS", "EXAMPLE AUTOPAY", "E-PYMT received", "ACH PMT"):
            assert core_matching.has_transfer_signal(text=token_text, counterparty_name="")

    def test_keyword_is_token_not_substring(self) -> None:
        assert not core_matching.has_transfer_signal(
            text="loan repayment plan", counterparty_name=""
        )
        assert not core_matching.has_transfer_signal(text="pmtx corp", counterparty_name="")

    def test_counterparty_name_matches_across_spacing(self) -> None:
        # Whole-token phrase form.
        assert core_matching.has_transfer_signal(
            text="TO EXAMPLE CARD ENDING 4433", counterparty_name="Example Card"
        )
        # Space-squashed bank spelling ("EXAMPLECARD" ~ "Example Card").
        assert core_matching.has_transfer_signal(
            text="EXAMPLECARD ONLINE 8842", counterparty_name="Example Card"
        )
        assert not core_matching.has_transfer_signal(
            text="CHIPOTLE 2419 DENVER", counterparty_name="Savings"
        )

    def test_counterparty_never_matches_inside_a_word(self) -> None:
        # An account named "Ridge" must not hit "BRIDGE TOLL".
        assert not core_matching.has_transfer_signal(
            text="BRIDGE TOLL 9921", counterparty_name="Ridge"
        )
        assert core_matching.has_transfer_signal(
            text="RIDGE EPAY RECEIVED", counterparty_name="Ridge"
        )

    def test_short_counterparty_never_signals(self) -> None:
        # A 1-3 char squashed name would prefix-match everywhere.
        assert not core_matching.has_transfer_signal(text="ACME PAYROLL X1", counterparty_name="X1")
        assert not core_matching.has_transfer_signal(
            text="HSA CONTRIBUTION EMPLOYER", counterparty_name="HSA"
        )

    @given(text=st.text(max_size=200), name=st.text(max_size=50))
    def test_never_crashes(self, text: str, name: str) -> None:
        core_matching.has_transfer_signal(text=text, counterparty_name=name)

    @given(name=st.text(max_size=50))
    def test_empty_text_never_signals(self, name: str) -> None:
        assert not core_matching.has_transfer_signal(text="", counterparty_name=name)


class TestAutoLinkAtImport:
    SIGNAL_PAYLOAD = two_account_payload(
        [
            {
                "id": "t-out",
                "posted": _epoch(10),
                "amount": "-500.00",
                "description": "TRANSFER TO SAVINGS",
            }
        ],
        [
            {
                "id": "t-in",
                "posted": _epoch(10),
                "amount": "500.00",
                "description": "TRANSFER FROM CHECKING",
            }
        ],
    )

    def test_signal_pair_auto_links_on_sync(
        self, harness: Harness, client: TestClient, migrated_engine: Engine
    ) -> None:
        harness.use_payload(self.SIGNAL_PAYLOAD)
        harness.connect_and_map_both()

        page = client.get("/transactions", params={"account": "assets.checking"}).json()
        (row,) = page["items"]
        assert row["is_transfer"] is True
        assert row["origin"] == "system"
        assert Decimal(row["amount"]) == Decimal("-500.00")
        assert row["transfer_account_path"] == "assets.savings"

        with migrated_engine.connect() as conn:
            voided = conn.execute(
                text("SELECT status, content_hash FROM transactions WHERE superseded_by = :m"),
                {"m": live_revision_id(row["id"])},
            ).all()
            actor = conn.execute(
                text("SELECT actor_token_id FROM audit_log WHERE action = 'transfer.auto_link'")
            ).scalar_one()
            payload_enc = conn.execute(
                text("SELECT payload_enc FROM events WHERE type = 'transfer.auto_linked'")
            ).scalar_one()
        assert len(voided) == 2
        assert all(status == "void" for status, _ in voided)
        assert all(content_hash is not None for _, content_hash in voided)
        assert actor is None
        event = crypto.decrypt_json(bytes(payload_enc))
        assert event["outgoing_status"] == "posted"
        assert event["incoming_status"] == "posted"
        assert event["pair_key"]

        accounts = client.get("/accounts", params={"include_balances": True}).json()
        checking = next(a for a in accounts if a["path"] == "assets.checking")
        savings = next(a for a in accounts if a["path"] == "assets.savings")
        assert Decimal(checking["balance"]) == Decimal("-500.00")
        assert Decimal(savings["balance"]) == Decimal("500.00")

    def test_reimport_after_auto_link_creates_zero_rows(
        self, harness: Harness, client: TestClient, migrated_engine: Engine
    ) -> None:
        harness.use_payload(self.SIGNAL_PAYLOAD)
        connection_id = harness.connect_and_map_both()

        def _tx_count() -> int:
            with migrated_engine.connect() as conn:
                return int(conn.execute(text("SELECT COUNT(*) FROM transactions")).scalar_one())

        before = _tx_count()
        result = harness.sync(connection_id)
        assert result["imported"] == 0
        assert result["skipped"] == 2  # both hashes live on the voided originals
        assert _tx_count() == before
        assert _event_count(migrated_engine, "transfer.auto_linked") == 1

    def test_no_signal_pair_stays_candidate(
        self, harness: Harness, client: TestClient, migrated_engine: Engine
    ) -> None:
        harness.use_payload(
            two_account_payload(
                [
                    {
                        "id": "n-out",
                        "posted": _epoch(10),
                        "amount": "-321.00",
                        "description": "CHECK 1042",
                    }
                ],
                [
                    {
                        "id": "n-in",
                        "posted": _epoch(11),
                        "amount": "321.00",
                        "description": "MOBILE CREDIT 8891",
                    }
                ],
            )
        )
        harness.connect_and_map_both()
        assert _event_count(migrated_engine, "transfer.auto_linked") == 0
        for path in ("assets.checking", "assets.savings"):
            (row,) = client.get("/transactions", params={"account": path}).json()["items"]
            assert row["is_transfer"] is False
            assert row["status"] == "posted"
        candidates = client.get("/matching/transfer-candidates").json()
        assert len(candidates) == 1

    def test_kill_switch_disables_pass_and_sweep_catches_up(
        self, harness: Harness, client: TestClient, migrated_engine: Engine
    ) -> None:
        resp = client.put("/config", json={"auto_match": "recommend"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["values"]["auto_match"] == "recommend"

        harness.use_payload(self.SIGNAL_PAYLOAD)
        connection_id = harness.connect_and_map_both()
        assert _event_count(migrated_engine, "transfer.auto_linked") == 0

        assert client.put("/config", json={"auto_match": "when_certain"}).status_code == 200
        # Next import-triggered pass links the already-imported pair.
        harness.sync(connection_id)
        assert _event_count(migrated_engine, "transfer.auto_linked") == 1

    def test_bank_pending_pairs_are_not_auto_linked(
        self, harness: Harness, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Pending rows can come back posted under a new hash; auto paths
        wait for posted (DESIGN §5)."""
        payload = two_account_payload(
            [
                {
                    "id": "p-out",
                    "posted": 0,
                    "transacted_at": _epoch(12),
                    "pending": True,
                    "amount": "-77.00",
                    "description": "TRANSFER TO SAVINGS",
                }
            ],
            [
                {
                    "id": "p-in",
                    "posted": 0,
                    "transacted_at": _epoch(12),
                    "pending": True,
                    "amount": "77.00",
                    "description": "TRANSFER FROM CHECKING",
                }
            ],
        )
        harness.use_payload(payload)
        harness.connect_and_map_both()
        assert _event_count(migrated_engine, "transfer.auto_linked") == 0
        for path in ("assets.checking", "assets.savings"):
            (row,) = client.get("/transactions", params={"account": path}).json()["items"]
            assert row["status"] == "pending"
            assert row["is_transfer"] is False


class TestAbsorb:
    def _manual_transfer(self, client: TestClient, *, status: str = "pending") -> str:
        resp = client.post(
            "/transactions/transfer",
            json={
                "from_account": "assets.checking",
                "to_account": "assets.savings",
                "amount": "500.00",
                "date": "2026-06-15",
                "status": status,
            },
        )
        assert resp.status_code == 201, resp.text
        tx_id: str = resp.json()["id"]
        return tx_id

    @pytest.mark.parametrize("operation", ["edit", "void", "post"])
    def test_write_follows_receipt_when_unlink_wins_race(
        self,
        harness: Harness,
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
        operation: str,
    ) -> None:
        harness.use_payload(two_account_payload([], []))
        connection = harness.connect_and_map_both()
        transfer = self._manual_transfer(client)
        harness.use_payload(
            two_account_payload(
                [],
                [
                    {
                        "id": "unlink-race-receipt",
                        "posted": _epoch(15),
                        "amount": "500.00",
                        "description": "TRANSFER FROM CHECKING",
                        "pending": operation != "edit",
                    }
                ],
            )
        )
        harness.sync(connection)
        if operation != "edit":
            (pending_receipt,) = [
                row
                for row in client.get(
                    "/transactions", params={"account": "assets.savings", "status": "pending"}
                ).json()["items"]
                if not row["is_transfer"]
            ]
            link = client.post(
                "/matching/confirm-transfer",
                json={"outgoing_id": transfer, "incoming_id": pending_receipt["id"]},
            )
            assert link.status_code == 200, link.text
        with migrated_engine.connect() as conn:
            receipt = conn.execute(
                text("SELECT id FROM transactions WHERE superseded_by = :transfer"),
                {"transfer": transfer},
            ).scalar_one()

        resolved, unlinked = Event(), Event()
        resolve = transaction_identity.resolve

        def pause(
            session: Session,
            supplied: uuid.UUID,
            *,
            role: transaction_identity.Role = "transaction",
        ) -> uuid.UUID:
            exact = resolve(session, supplied, role=role)
            if supplied == receipt and not resolved.is_set():
                assert str(exact) == transfer
                resolved.set()
                assert unlinked.wait(10)
            return exact

        monkeypatch.setattr(transaction_identity, "resolve", pause)
        payee = "Example Receipt Payee"
        path = f"/transactions/{receipt}"
        requests = {
            "edit": ("PATCH", path, {"payee": payee}),
            "void": ("POST", f"{path}/void", {"reason": "information_only"}),
            "post": ("POST", f"{path}/post", None),
        }
        method, address, body = requests[operation]
        with ThreadPoolExecutor(max_workers=1) as executor:
            request = executor.submit(client.request, method, address, json=body)
            try:
                assert resolved.wait(10)
                response = client.post(f"/transactions/{transfer}/unlink-transfer")
                assert response.status_code == 200, response.text
            finally:
                unlinked.set()
            result = request.result(timeout=10)

        assert result.status_code == 200, result.text
        assert result.json()["id"] == str(receipt)
        restored = client.get(path).json()
        survivor = client.get(f"/transactions/{transfer}").json()
        assert restored["status"] == ("void" if operation == "void" else "posted")
        assert survivor["status"] == ("posted" if operation == "edit" else "pending")
        assert survivor["is_transfer"]
        if operation == "edit":
            assert restored["payee"] == payee
            assert survivor["payee"] != payee
        if operation == "void":
            assert restored["void"]["reason"] == "information_only"
            assert survivor["void"] is None

    def test_late_counterpart_with_signal_is_absorbed(
        self, harness: Harness, client: TestClient, migrated_engine: Engine
    ) -> None:
        harness.use_payload(two_account_payload([], []))
        connection_id = harness.connect_and_map_both()
        transfer_id = self._manual_transfer(client, status="pending")

        harness.use_payload(
            two_account_payload(
                [],
                [
                    {
                        "id": "late-in",
                        "posted": _epoch(15),
                        "amount": "500.00",
                        "description": "TRANSFER FROM CHECKING",
                    }
                ],
            )
        )
        harness.sync(connection_id)

        with migrated_engine.connect() as conn:
            absorbed = conn.execute(
                text(
                    "SELECT status, superseded_by::text FROM transactions"
                    " WHERE content_hash IS NOT NULL AND origin = 'import'"
                )
            ).one()
        assert absorbed.status == "void"
        assert absorbed.superseded_by == transfer_id
        assert _event_count(migrated_engine, "transfer.absorbed") == 1

        # The bank posting one side is authoritative for the whole transfer.
        assert client.get(f"/transactions/{transfer_id}").json()["status"] == "posted"

        accounts = client.get("/accounts", params={"include_balances": True}).json()
        savings = next(a for a in accounts if a["path"] == "assets.savings")
        assert Decimal(savings["balance"]) == Decimal("500.00")  # no duplicate leg

    def test_under_recommend_a_late_counterpart_waits_as_a_card(
        self, harness: Harness, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Under "Recommend" a bank row for a transfer the person recorded
        joins it only when approved (decision 196, which ends 186's exception
        for absorbs): until then it is a card and both rows count."""
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        harness.use_payload(two_account_payload([], []))
        connection_id = harness.connect_and_map_both()
        transfer_id = self._manual_transfer(client, status="posted")

        harness.use_payload(
            two_account_payload(
                [],
                [
                    {
                        "id": "late-in",
                        "posted": _epoch(15),
                        "amount": "500.00",
                        "description": "TRANSFER FROM CHECKING",
                    }
                ],
            )
        )
        harness.sync(connection_id)

        assert _event_count(migrated_engine, "transfer.absorbed") == 0
        # Offered (the register's candidate; these synthetic dates are older
        # than the inbox's 60 days, so no card).
        candidates = client.get("/matching/transfer-candidates").json()
        assert [c["outgoing_id"] for c in candidates] == [transfer_id]
        accounts = client.get("/accounts", params={"include_balances": True}).json()
        savings = next(a for a in accounts if a["path"] == "assets.savings")
        assert Decimal(savings["balance"]) == Decimal("1000.00")  # until approved

    def test_under_recommend_a_rule_to_a_fed_account_waits_for_the_card(
        self, harness: Harness, client: TestClient, migrated_engine: Engine
    ) -> None:
        """#1089 round 2 (F1): under "Recommend", a rule naming an account with
        a feed leaves the row as it is. The counterpart's arrival produces
        one transfer_pair card."""
        from datetime import time, timedelta

        from tests.conftest import today
        from tests.test_transfer_pair_suggestions import _categorize_pass, _categorize_rule

        def recent(days_ago: int) -> int:
            # Inside the card window: the newer row at most 60 days old.
            on = today() - timedelta(days=days_ago)
            return int(datetime.combine(on, time(12), tzinfo=UTC).timestamp())

        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        harness.use_payload(two_account_payload([], []))
        connection_id = harness.connect_and_map_both()
        out_row = {
            "id": "first-out",
            "posted": recent(3),
            "amount": "-500.00",
            "description": "ONLINE TRANSFER TO RESERVE",
        }
        harness.use_payload(two_account_payload([out_row], []))
        harness.sync(connection_id)
        _categorize_rule(client, "online transfer", "[assets.savings]")

        assert _categorize_pass()["rule"] == 0
        (checking_row,) = client.get("/transactions", params={"account": "assets.checking"}).json()[
            "items"
        ]
        assert checking_row["is_transfer"] is False
        harness.use_payload(
            two_account_payload(
                [out_row],
                [
                    {
                        "id": "later-in",
                        "posted": recent(2),
                        "amount": "500.00",
                        "description": "TRANSFER FROM CHECKING",
                    }
                ],
            )
        )
        harness.sync(connection_id)
        _categorize_pass()

        assert _event_count(migrated_engine, "transfer.absorbed") == 0
        assert _event_count(migrated_engine, "transfer.auto_linked") == 0
        cards = client.get(
            "/suggestions", params={"kind": "transfer_pair", "status": "open"}
        ).json()
        assert len(cards) == 1
        accounts = client.get("/accounts", params={"include_balances": True}).json()
        balance = {a["path"]: Decimal(a["balance"]) for a in accounts}
        assert (balance["assets.checking"], balance["assets.savings"]) == (
            Decimal("-500.00"),
            Decimal("500.00"),
        )

    def test_late_counterpart_without_signal_joins_by_amount_and_date(
        self, harness: Harness, client: TestClient, migrated_engine: Engine
    ) -> None:
        harness.use_payload(two_account_payload([], []))
        connection_id = harness.connect_and_map_both()
        transfer_id = self._manual_transfer(client, status="posted")

        harness.use_payload(
            two_account_payload(
                [],
                [
                    {
                        "id": "plain-in",
                        "posted": _epoch(15),
                        "amount": "500.00",
                        "description": "ATM CREDIT 512",
                    }
                ],
            )
        )
        harness.sync(connection_id)

        # Decision 196: the exact amount within the window is the evidence;
        # the text need not name a transfer.
        assert _event_count(migrated_engine, "transfer.absorbed") == 1
        rows = client.get("/transactions", params={"account": "assets.savings"}).json()["items"]
        assert len(rows) == 1  # the transfer leg only: the import joined it
        assert client.get(f"/transactions/{transfer_id}").json()["status"] == "posted"
