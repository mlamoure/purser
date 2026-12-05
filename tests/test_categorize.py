"""AI categorization: deterministic memory, BYO providers, provenance,
corrections feeding back — and full function with AI off."""

import json
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser import crypto
from tests.conftest import today


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    admin_client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    )
    for name, path in [
        ("Uncategorized", "expenses.uncategorized"),
        ("Dining", "expenses.dining"),
        ("Groceries", "expenses.groceries"),
    ]:
        admin_client.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )


def _pending(client: TestClient, payee: str, category: str = "expenses.uncategorized") -> str:
    resp = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": category,
            "amount": "-25.00",
            "date": today().isoformat(),
            "payee": payee,
            "status": "pending",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _posted(client: TestClient, payee: str, category: str) -> None:
    resp = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": category,
            "amount": "-20.00",
            "date": today().isoformat(),
            "payee": payee,
            "status": "posted",
        },
    )
    assert resp.status_code == 201


def _ai_env(monkeypatch: pytest.MonkeyPatch, provider: str, model: str = "test-model") -> None:
    import purser.config

    monkeypatch.setenv("PURSER_AI_PROVIDER", provider)
    monkeypatch.setenv("PURSER_AI_MODEL", model)
    monkeypatch.setenv("PURSER_AI_API_KEY", "test-key")
    purser.config.get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_settings():
    import purser.config

    yield
    purser.config.get_settings.cache_clear()


class TestAiOff:
    def test_fully_usable_with_no_provider(self, seeded: None, client: TestClient) -> None:
        _pending(client, "Mystery Shop")
        assert client.get("/categorize/status").json() == {
            "provider": "none",
            "model": "",
            "configured": False,
            "daily_limit": 200,
            "asked_today": 0,
            "remaining_today": 200,
            "waiting": 1,
            "unplaced": 0,
        }
        stats = client.post("/categorize/run").json()
        assert stats == {
            "rule": 0,
            "deterministic": 0,
            "ai": 0,
            "unresolved": 1,
            "deferred": 0,
        }


class TestDeterministicMemory:
    def test_accepted_history_categorizes_without_a_model(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        # Two accepted Chipotle transactions in dining = payee memory.
        _posted(client, "Chipotle", "expenses.dining")
        _posted(client, "Chipotle", "expenses.dining")
        tx_id = _pending(client, "Chipotle")

        stats = client.post("/categorize/run").json()
        assert stats["deterministic"] == 1
        detail = client.get(f"/transactions/{tx_id}").json()
        assert detail["category_path"] == "expenses.dining"

        with migrated_engine.connect() as conn:
            enc = conn.execute(
                text(
                    "SELECT before_after_enc FROM audit_log "
                    "WHERE action = 'transaction.categorize' AND entity_id = :id"
                ),
                {"id": tx_id},
            ).scalar_one()
            row = json.loads(crypto.decrypt(bytes(enc)))
        assert row["after"]["source"] == "deterministic"

    def test_one_occurrence_is_enough(self, seeded: None, client: TestClient) -> None:
        """#1134: one accepted row is the payee's memory (no two-row minimum)."""
        _posted(client, "New Cafe", "expenses.dining")  # only once
        tx_id = _pending(client, "New Cafe")
        stats = client.post("/categorize/run").json()
        assert stats["deterministic"] == 1
        assert client.get(f"/transactions/{tx_id}").json()["category_path"] == "expenses.dining"


def _mock_ai_transport(reply: str, seen: list[dict]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        if request.url.host == "api.anthropic.com":
            return httpx.Response(200, json={"content": [{"text": reply}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    return httpx.MockTransport(handler)


def _patch_http(monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport) -> None:
    real_client = httpx.Client

    def patched(*args: object, **kwargs: object) -> httpx.Client:
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "Client", patched)


class TestProviders:
    @pytest.mark.parametrize("provider", ["openai", "anthropic"])
    def test_model_suggestion_lands_with_provenance(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
        provider: str,
    ) -> None:
        _ai_env(monkeypatch, provider)
        seen: list[dict] = []
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "expenses.groceries", "confidence": 0.87}', seen),
        )
        tx_id = _pending(client, "Trader Joes")
        stats = client.post("/categorize/run").json()
        assert stats["ai"] == 1

        detail = client.get(f"/transactions/{tx_id}").json()
        assert detail["category_path"] == "expenses.groceries"
        assert detail["status"] == "pending"  # normal review rules still apply

        with migrated_engine.connect() as conn:
            enc = conn.execute(
                text(
                    "SELECT before_after_enc FROM audit_log "
                    "WHERE action = 'transaction.categorize' AND entity_id = :id"
                ),
                {"id": tx_id},
            ).scalar_one()
            row = json.loads(crypto.decrypt(bytes(enc)))
        provenance = row["after"]
        assert provenance["source"] == "ai"
        assert provenance["model"] == "test-model"
        assert provenance["provider"] == provider
        assert provenance["confidence"] == 0.87
        # The model only ever saw the category list + one transaction.
        assert seen and "expenses.groceries" in json.dumps(seen[0])

    def test_out_of_list_reply_is_rejected(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ai_env(monkeypatch, "openai")
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "expenses.made_up", "confidence": 0.9}', []),
        )
        _pending(client, "Trader Joes")
        stats = client.post("/categorize/run").json()
        assert stats["unresolved"] == 1


class TestCorrectionsFeedback:
    def test_correction_improves_deterministic_hit_rate(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ai_env(monkeypatch, "openai")
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "expenses.dining", "confidence": 0.6}', []),
        )
        # Model (wrongly) says dining; the human corrects both to groceries
        # and accepts them (posts). Only posted history seeds payee memory.
        first = _pending(client, "Corner Market")
        second = _pending(client, "Corner Market")
        client.post("/categorize/run")
        for tx in (first, second):
            client.patch(f"/transactions/{tx}", json={"category": "expenses.groceries"})
            assert client.post(f"/transactions/{tx}/post").status_code == 200

        # Next time the same payee shows up, the accepted history wins —
        # deterministic, no model call needed.
        third = _pending(client, "Corner Market")
        stats = client.post("/categorize/run").json()
        assert stats["deterministic"] == 1
        assert stats["ai"] == 0
        assert client.get(f"/transactions/{third}").json()["category_path"] == "expenses.groceries"

    def test_pending_ai_guesses_do_not_seed_deterministic_memory(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two AI suggestions nobody confirmed must not launder into 'deterministic'
        for the third transaction — payee memory is posted-only."""
        _ai_env(monkeypatch, "openai")
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "expenses.dining", "confidence": 0.9}', []),
        )
        _pending(client, "Laundry Co")
        _pending(client, "Laundry Co")
        stats = client.post("/categorize/run").json()
        assert stats["ai"] == 2  # both suggestions land, still pending

        # Provider off: with no accepted history, the third stays unresolved.
        import purser.config

        monkeypatch.setenv("PURSER_AI_PROVIDER", "none")
        purser.config.get_settings.cache_clear()
        third = _pending(client, "Laundry Co")
        stats = client.post("/categorize/run").json()
        assert stats == {
            "rule": 0,
            "deterministic": 0,
            "ai": 0,
            "unresolved": 1,
            "deferred": 0,
        }
        detail = client.get(f"/transactions/{third}").json()
        assert detail["category_path"] == "expenses.uncategorized"


class TestConfidenceFloor:
    """ai_min_confidence (decision 141): a model guess below it is not
    applied, so the row stays uncategorized — and a bank-sync row with no
    category is what needs review. The bracket bar is max(0.85, floor)."""

    def test_the_default_floor_is_point_seven(self) -> None:
        from purser.config import Settings

        assert Settings().ai_min_confidence == 0.7

    @pytest.mark.parametrize(("confidence", "applied"), [(0.69, False), (0.7, True)])
    def test_a_guess_below_the_floor_is_not_applied(
        self,
        seeded: None,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        confidence: float,
        applied: bool,
    ) -> None:
        _ai_env(monkeypatch, "openai")
        _patch_http(
            monkeypatch,
            _mock_ai_transport(
                json.dumps({"category": "expenses.groceries", "confidence": confidence}), []
            ),
        )
        tx_id = _pending(client, "Synthetic Market")
        stats = client.post("/categorize/run").json()
        assert (stats["ai"], stats["unresolved"]) == ((1, 0) if applied else (0, 1))
        detail = client.get(f"/transactions/{tx_id}").json()
        assert detail["category_path"] == (
            "expenses.groceries" if applied else "expenses.uncategorized"
        )

    def test_the_floor_is_a_runtime_setting(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ai_env(monkeypatch, "openai")
        seen: list[dict] = []
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "expenses.groceries", "confidence": 0.8}', seen),
        )
        resp = client.put("/config", json={"ai_min_confidence": 0.9})
        assert resp.status_code == 200, resp.text
        assert resp.json()["values"]["ai_min_confidence"] == 0.9
        assert client.put("/config", json={"ai_min_confidence": 1.5}).status_code == 422
        held = _pending(client, "Synthetic Market")
        assert client.post("/categorize/run").json()["unresolved"] == 1
        assert client.delete("/config/ai_min_confidence").status_code == 200
        # The new floor applies to rows asked from now on. The row already
        # asked is not sent again (#776): the model's answer would be the same.
        fresh = _pending(client, "Synthetic Grocer")
        stats = client.post("/categorize/run").json()
        assert (stats["ai"], stats["unresolved"]) == (1, 1)
        assert len(seen) == 2
        paths = {
            tx: client.get(f"/transactions/{tx}").json()["category_path"] for tx in (held, fresh)
        }
        assert paths == {held: "expenses.uncategorized", fresh: "expenses.groceries"}

    def test_a_floor_above_the_bracket_bar_raises_it(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _real_account(client, "Savings", "assets.savings")
        _ai_env(monkeypatch, "openai")
        monkeypatch.setenv("PURSER_AI_MIN_CONFIDENCE", "0.95")
        import purser.config

        purser.config.get_settings.cache_clear()
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "[assets.savings]", "confidence": 0.9}', []),
        )
        tx_id = _pending(client, "Online Transfer")
        stats = client.post("/categorize/run").json()
        assert (stats["ai"], stats["unresolved"]) == (0, 1)
        assert client.get(f"/transactions/{tx_id}").json()["is_transfer"] is False


class TestProviderFailures:
    """A failing provider never breaks the run: deterministic results
    survive and are audit-recorded; affected rows count as unresolved."""

    def _seed_mixed_work(self, client: TestClient) -> str:
        # Accepted history for Chipotle (deterministic hit); none for Trader Joes.
        _posted(client, "Chipotle", "expenses.dining")
        _posted(client, "Chipotle", "expenses.dining")
        deterministic_tx = _pending(client, "Chipotle")
        _pending(client, "Trader Joes")
        return deterministic_tx

    def _assert_deterministic_survived(
        self, client: TestClient, migrated_engine: Engine, tx_id: str
    ) -> None:
        detail = client.get(f"/transactions/{tx_id}").json()
        assert detail["category_path"] == "expenses.dining"
        with migrated_engine.connect() as conn:
            enc = conn.execute(
                text(
                    "SELECT before_after_enc FROM audit_log "
                    "WHERE action = 'transaction.categorize' AND entity_id = :id"
                ),
                {"id": tx_id},
            ).scalar_one()
            row = json.loads(crypto.decrypt(bytes(enc)))
        assert row["after"]["source"] == "deterministic"

    def test_http_500_counts_unresolved_and_keeps_deterministic(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai_env(monkeypatch, "openai")
        _patch_http(monkeypatch, httpx.MockTransport(lambda request: httpx.Response(500)))
        deterministic_tx = self._seed_mixed_work(client)

        resp = client.post("/categorize/run")
        assert resp.status_code == 200  # provider failure never surfaces as a 500
        assert resp.json() == {
            "rule": 0,
            "deterministic": 1,
            "ai": 0,
            "unresolved": 1,
            "deferred": 0,
        }
        self._assert_deterministic_survived(client, migrated_engine, deterministic_tx)

    def test_connection_error_stops_after_first_failure(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai_env(monkeypatch, "openai")
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            raise httpx.ConnectError("connection refused")

        _patch_http(monkeypatch, httpx.MockTransport(handler))
        deterministic_tx = self._seed_mixed_work(client)
        _pending(client, "Corner Market")  # a second AI candidate

        resp = client.post("/categorize/run")
        assert resp.status_code == 200
        assert resp.json() == {
            "rule": 0,
            "deterministic": 1,
            "ai": 0,
            "unresolved": 2,
            "deferred": 0,
        }
        # A down provider costs ONE failed call, not one per transaction.
        assert len(calls) == 1
        self._assert_deterministic_survived(client, migrated_engine, deterministic_tx)

    def test_malformed_envelope_counts_unresolved(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai_env(monkeypatch, "openai")
        _patch_http(
            monkeypatch,
            httpx.MockTransport(lambda request: httpx.Response(200, json={"weird": True})),
        )
        deterministic_tx = self._seed_mixed_work(client)

        resp = client.post("/categorize/run")
        assert resp.status_code == 200
        assert resp.json() == {
            "rule": 0,
            "deterministic": 1,
            "ai": 0,
            "unresolved": 1,
            "deferred": 0,
        }
        self._assert_deterministic_survived(client, migrated_engine, deterministic_tx)


class TestBornCategorizedImports:
    """Issue #111: the deterministic pass runs at import — rows are born
    categorized when payee memory knows the payee."""

    def _import_row(
        self,
        migrated_engine: Engine,
        payee: str,
        *,
        tx_hash: str,
        account_path: str = "assets.checking",
        amount: str = "-25.00",
    ) -> str:
        """Run the importer's creation path directly (no feed harness needed)."""
        import purser.db
        from purser import ledger
        from purser.core import ledger as core
        from purser.feed.importer import category_for_new_row

        with purser.db.get_sessionmaker()() as session:
            account = ledger.account_by_path(session, account_path)
            category, from_memory = category_for_new_row(
                session, payee_name=payee, account=account, income=Decimal(amount) > 0
            )
            tx = ledger.create_flat_transaction(
                session,
                account_ref=str(account.id),
                category_ref=str(category.id),
                amount=core.quantize(Decimal(amount)),
                date=today(),
                payee_name=payee,
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=tx_hash,
            )
            session.commit()
            assert from_memory in (True, False)
            return str(tx.id)

    def test_known_payee_imports_born_categorized(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _posted(client, "Chipotle", "expenses.dining")
        _posted(client, "Chipotle", "expenses.dining")
        tx_id = self._import_row(migrated_engine, "Chipotle", tx_hash="h-born-1")
        detail = client.get(f"/transactions/{tx_id}").json()
        assert detail["category_path"] == "expenses.dining"
        assert detail["status"] == "posted"  # born categorized — no correction chain
        assert detail["reverses_id"] is None

    def test_one_occurrence_is_enough_at_import(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _posted(client, "One Timer", "expenses.dining")  # one row is the memory (#1134)
        tx_id = self._import_row(migrated_engine, "One Timer", tx_hash="h-born-2")
        assert client.get(f"/transactions/{tx_id}").json()["category_path"] == "expenses.dining"

    def test_an_imported_row_learns_from_its_account_and_direction(
        self, accounts: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """#1134 at import: the feed and file importers ask with the incoming
        row's account and sign, before the row exists."""
        _entry(client, "Broker", DIVIDENDS, account=BROKER, amount="12.00")
        _entry(client, "Example Store", CLOTHING)
        _entry(client, "Example Cafe", "expenses.dining", account=CARD_A)

        def born(payee: str, tx_hash: str, **row: str) -> str:
            tx_id = self._import_row(migrated_engine, payee, tx_hash=tx_hash, **row)
            category: str = client.get(f"/transactions/{tx_id}").json()["category_path"]
            return category

        assert born("Broker", "h-1134-1", amount="-500.00") == "expenses.uncategorized"
        assert born("Broker", "h-1134-2", account_path=BROKER, amount="12.00") == DIVIDENDS
        assert born("Example Store", "h-1134-3", amount="15.00") == "income.uncategorized"
        assert born("Example Cafe", "h-1134-4", account_path=CARD_B) == "expenses.dining"

    def test_pending_history_never_seeds_import_categorization(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """The laundering guard extends to import time: unconfirmed pendings
        must not become 'deterministic' answers."""
        _pending(client, "Fresh Payee")
        _pending(client, "Fresh Payee")
        tx_id = self._import_row(migrated_engine, "Fresh Payee", tx_hash="h-born-3")
        assert (
            client.get(f"/transactions/{tx_id}").json()["category_path"] == "expenses.uncategorized"
        )


class TestPostedCoverage:
    """Issue #111: the categorization pass covers posted rows via the
    standard reversal+replacement correction."""

    def test_posted_row_corrected_with_rule_origin(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        _posted(client, "Chipotle", "expenses.dining")
        _posted(client, "Chipotle", "expenses.dining")
        stale_id = _pending(client, "Chipotle")
        # Post it while still uncategorized — the pre-0.5.0 gap.
        assert client.post(f"/transactions/{stale_id}/post").status_code == 200

        stats = client.post("/categorize/run").json()
        assert stats["deterministic"] == 1

        # The original is corrected exactly once; the chain head carries the
        # category and origin=rule; balances stay exact.
        page = client.get(
            "/transactions", params={"account": "assets.checking", "status": "posted"}
        ).json()
        head = next(
            t
            for t in page["items"]
            if t["category_path"] == "expenses.dining" and t["origin"] == "rule"
        )
        assert head["id"] != stale_id
        with migrated_engine.connect() as conn:
            balance = conn.execute(
                text(
                    "SELECT COALESCE(SUM(p.amount),0) FROM postings p"
                    " JOIN accounts a ON a.id = p.account_id"
                    " JOIN transactions t ON t.id = p.transaction_id"
                    " WHERE a.path = 'assets.checking' AND t.status IN ('pending','posted')"
                )
            ).scalar_one()
        assert str(balance) == "-65.0000"  # 2x -20 posted + corrected -25

        # A second run never re-corrects.
        again = client.post("/categorize/run").json()
        assert again["deterministic"] == 0

    def test_a_write_token_corrects_posted_rows_too(self, seeded: None, client: TestClient) -> None:
        """#436: an agent's run acts with the user's authority — a posted row
        is corrected like the scheduled pass corrects it."""
        _posted(client, "Chipotle", "expenses.dining")
        _posted(client, "Chipotle", "expenses.dining")
        stale_id = _pending(client, "Chipotle")
        assert client.post(f"/transactions/{stale_id}/post").status_code == 200

        token = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]}).json()[
            "token"
        ]
        stats = client.post("/categorize/run", headers={"Authorization": f"Bearer {token}"}).json()
        assert "skipped_posted" not in stats
        assert stats["deterministic"] == 1

    def test_category_source_surfaces_with_provenance_param(
        self, seeded: None, client: TestClient
    ) -> None:
        _posted(client, "Chipotle", "expenses.dining")
        _posted(client, "Chipotle", "expenses.dining")
        pending_id = _pending(client, "Chipotle")
        client.post("/categorize/run")

        plain = client.get("/transactions", params={"account": "assets.checking"}).json()
        assert all(t["category_source"] is None for t in plain["items"])

        page = client.get(
            "/transactions",
            params={"account": "assets.checking", "with_category_provenance": "true"},
        ).json()
        row = next(t for t in page["items"] if t["id"] == pending_id)
        assert row["category_source"] == "deterministic"


# --------------------------------------------------------------------------
# Transfer categorization (issue #183, DESIGN §11.1 / decision 49)
# --------------------------------------------------------------------------


def _real_account(client: TestClient, name: str, path: str, type_: str = "savings") -> str:
    resp = client.post("/accounts", json={"name": name, "type": type_, "path": path})
    assert resp.status_code == 201, resp.text
    account_id: str = resp.json()["id"]
    return account_id


class TestTransferCategorization:
    """Before #183 a transfer row had NO correct answer available: §3.2 omits
    transfer categories because the category FIELD carries them, and the
    option list was virtual-accounts-only. The classifier could only mislabel
    the row or leave it uncategorized."""

    def test_option_list_offers_real_accounts_and_omits_the_rows_own(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _real_account(client, "Savings", "assets.savings")
        hidden = _real_account(client, "Old Card", "liabilities.oldcard", type_="credit_card")
        assert client.patch(f"/accounts/{hidden}", json={"hidden": True}).status_code == 200

        _ai_env(monkeypatch, "openai")
        seen: list[dict] = []
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "expenses.groceries", "confidence": 0.9}', seen),
        )
        _pending(client, "Trader Joes")
        client.post("/categorize/run")

        prompt = json.dumps(seen[0])
        assert "[assets.savings]" in prompt
        # A transfer to itself is not a legal answer.
        assert "[assets.checking]" not in prompt
        # Hidden accounts stay out of the option list.
        assert "[liabilities.oldcard]" not in prompt

    def test_bracket_reply_converts_the_row_to_a_transfer(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _real_account(client, "Savings", "assets.savings")
        _ai_env(monkeypatch, "openai")
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "[assets.savings]", "confidence": 0.95}', []),
        )
        tx_id = _pending(client, "Online Transfer")
        stats = client.post("/categorize/run").json()
        assert stats["ai"] == 1

        detail = client.get(f"/transactions/{tx_id}").json()
        assert detail["is_transfer"] is True
        assert detail["transfer_account_path"] == "assets.savings"
        # Two REAL legs, no virtual one — this is the shape recategorize_posted
        # cannot produce, which is why _apply_category has to delegate.
        paths = sorted(p["account_path"] for p in detail["postings"])
        assert paths == ["assets.checking", "assets.savings"]

    def test_virtual_reply_still_takes_the_leg_swap_path(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _real_account(client, "Savings", "assets.savings")
        _ai_env(monkeypatch, "openai")
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "expenses.groceries", "confidence": 0.9}', []),
        )
        tx_id = _pending(client, "Trader Joes")
        client.post("/categorize/run")

        detail = client.get(f"/transactions/{tx_id}").json()
        assert detail["category_path"] == "expenses.groceries"
        assert detail["is_transfer"] is False

    def test_bracket_below_the_confidence_bar_leaves_the_row_uncategorized(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bracket answer restructures the row and moves a second account's
        balance, and the merge it may trigger is balance-neutral so §7.3
        cannot detect a bad one. The bar stands in for that missing check."""
        from purser.categorize import BRACKET_MIN_CONFIDENCE

        _real_account(client, "Savings", "assets.savings")
        _ai_env(monkeypatch, "openai")
        low = BRACKET_MIN_CONFIDENCE - 0.1
        _patch_http(
            monkeypatch,
            _mock_ai_transport(json.dumps({"category": "[assets.savings]", "confidence": low}), []),
        )
        tx_id = _pending(client, "Online Transfer")
        stats = client.post("/categorize/run").json()
        assert stats["unresolved"] == 1
        assert stats["ai"] == 0

        detail = client.get(f"/transactions/{tx_id}").json()
        assert detail["is_transfer"] is False
        assert detail["category_path"] == "expenses.uncategorized"

    def test_an_ordinary_category_is_not_held_to_the_bracket_bar(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The higher bar applies to bracket answers ONLY — an ordinary
        category at the same confidence must still land."""
        from purser.categorize import BRACKET_MIN_CONFIDENCE

        _real_account(client, "Savings", "assets.savings")
        _ai_env(monkeypatch, "openai")
        low = BRACKET_MIN_CONFIDENCE - 0.1
        _patch_http(
            monkeypatch,
            _mock_ai_transport(
                json.dumps({"category": "expenses.groceries", "confidence": low}), []
            ),
        )
        _pending(client, "Trader Joes")
        stats = client.post("/categorize/run").json()
        assert stats["ai"] == 1

    def test_a_bracket_naming_no_real_account_is_rejected(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _real_account(client, "Savings", "assets.savings")
        _ai_env(monkeypatch, "openai")
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "[assets.imaginary]", "confidence": 0.99}', []),
        )
        _pending(client, "Online Transfer")
        stats = client.post("/categorize/run").json()
        assert stats["unresolved"] == 1

    def test_the_system_path_will_not_merge_a_pending_counterpart(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DESIGN §11 rule 5: the model names the ACCOUNT; which rows pair
        stays deterministic, and `auto_link_pass` is posted-only on purpose —
        a bank-pending row can come back posted under a different description,
        and consuming it in a merge first turns that rehash into a duplicated
        leg. The explicit user conversion may still merge a pending row."""
        _real_account(client, "Savings", "assets.savings")
        counterpart = client.post(
            "/transactions",
            json={
                "account": "assets.savings",
                "category": "expenses.uncategorized",
                "amount": "25.00",
                "date": today().isoformat(),
                "payee": "Online Transfer",
                "status": "pending",
            },
        )
        assert counterpart.status_code == 201, counterpart.text
        counterpart_id = counterpart.json()["id"]

        _ai_env(monkeypatch, "openai")
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "[assets.savings]", "confidence": 0.99}', []),
        )
        tx_id = _pending(client, "Online Transfer")
        assert client.post(f"/transactions/{tx_id}/post").status_code == 200
        client.post("/categorize/run")

        # The row became a one-sided transfer of its own...
        detail = client.get(f"/transactions/{tx_id}").json()
        assert detail["status"] in {"posted", "void"}
        # ...and the pending counterpart was NOT consumed.
        other = client.get(f"/transactions/{counterpart_id}").json()
        assert other["status"] == "pending"
        assert other["is_transfer"] is False

    def test_the_system_path_respects_unlink_suppression(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`_absorb_target_for_convert` documents "explicit user intent: no
        unlink suppression" — true for a human typing [account], false for an
        automated pass, which would otherwise re-merge a pair the user just
        unlinked on every sync."""
        _real_account(client, "Savings", "assets.savings")
        out_id = _pending(client, "Online Transfer")
        assert client.post(f"/transactions/{out_id}/post").status_code == 200
        incoming = client.post(
            "/transactions",
            json={
                "account": "assets.savings",
                "category": "expenses.uncategorized",
                "amount": "25.00",
                "date": today().isoformat(),
                "payee": "Online Transfer",
                "status": "posted",
            },
        )
        assert incoming.status_code == 201, incoming.text
        in_id = incoming.json()["id"]

        merged = client.post(
            "/matching/confirm-transfer", json={"outgoing_id": out_id, "incoming_id": in_id}
        )
        assert merged.status_code == 200, merged.text
        merged_id = merged.json()["merged_transaction_id"]
        assert client.post(f"/transactions/{merged_id}/unlink-transfer").status_code == 200

        # Unlink resurrects each voided original as a fresh CLONE with a new
        # id (decision 29 — the content_hash moves onto it), so capture the
        # live rows rather than reusing the pre-merge ids.
        def live_savings() -> set[str]:
            page = client.get(
                "/transactions", params={"account": "assets.savings", "status": ["posted"]}
            ).json()
            return {t["id"] for t in page["items"]}

        before = live_savings()
        assert len(before) == 1

        _ai_env(monkeypatch, "openai")
        _patch_http(
            monkeypatch,
            _mock_ai_transport('{"category": "[assets.savings]", "confidence": 0.99}', []),
        )
        client.post("/categorize/run")

        # A merge would VOID the savings clone, dropping it out of the live
        # set. It survives: the checking clone took the ordinary posted
        # conversion (reversal + transfer-shaped replacement) instead, which
        # is why the set grows by that replacement's savings leg rather than
        # staying equal.
        assert before <= live_savings(), (
            "the automated pass re-consumed a pair the user explicitly unlinked"
        )


SALARY, TAXES = "income.salary", "expenses.taxes"
EMPLOYER = "Example Employer"


def _paycheck_categories(client: TestClient) -> None:
    for name, type_, path in (
        ("Salary", "category_income", SALARY),
        ("Taxes", "category_expense", TAXES),
    ):
        resp = client.post("/categories", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text


def _deposit(client: TestClient, category: str, amount: str, status: str = "posted") -> str:
    resp = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": category,
            "amount": amount,
            "date": today().isoformat(),
            "payee": EMPLOYER,
            "status": status,
        },
    )
    assert resp.status_code == 201, resp.text
    tx_id: str = resp.json()["id"]
    return tx_id


def _split_paycheck(client: TestClient) -> None:
    """A posted deposit a person split into gross pay and three tax lines."""
    tx_id = _deposit(client, "expenses.uncategorized", "2300.00")
    lines = [
        {"category": SALARY, "amount": "3000.00"},
        {"category": TAXES, "amount": "-400.00"},
        {"category": TAXES, "amount": "-200.00"},
        {"category": TAXES, "amount": "-100.00"},
    ]
    resp = client.put(f"/transactions/{tx_id}/split", json={"lines": lines})
    assert resp.status_code == 200, resp.text


class TestPayeeMemoryCountsFlatRows:
    """#1077: a split's lines say what the parts of one row are, not what the
    payee is. Payee memory counts flat rows only."""

    def _next_deposit(self, client: TestClient) -> str | None:
        tx_id = _deposit(client, "expenses.uncategorized", "2300.00", status="pending")
        client.post("/categorize/run")
        category: str | None = client.get(f"/transactions/{tx_id}").json()["category_path"]
        return category

    def test_split_history_alone_teaches_nothing(self, seeded: None, client: TestClient) -> None:
        _paycheck_categories(client)
        for _ in range(3):
            _split_paycheck(client)
        assert self._next_deposit(client) == "expenses.uncategorized"

    def test_flat_history_is_remembered(self, seeded: None, client: TestClient) -> None:
        _paycheck_categories(client)
        _deposit(client, SALARY, "2300.00")
        _deposit(client, SALARY, "2300.00")
        assert self._next_deposit(client) == SALARY

    def test_flat_rows_are_remembered_beside_splits(self, seeded: None, client: TestClient) -> None:
        _paycheck_categories(client)
        for _ in range(3):
            _split_paycheck(client)
        _deposit(client, SALARY, "2300.00")
        _deposit(client, SALARY, "2300.00")
        assert self._next_deposit(client) == SALARY


# #1134, decision 212: payee memory is the category last chosen for the
# payee on the row's own account, for money going the same way; with no
# history there, the last choice on another account of the same type.
CARD_A, CARD_B, BROKER = "liabilities.card_a", "liabilities.card_b", "assets.broker"
CLOTHING, REFUNDS, DIVIDENDS = "expenses.clothing", "income.refunds", "income.dividends"


@pytest.fixture
def accounts(seeded: None, admin_client: TestClient) -> None:
    """Beside ``seeded``'s checking account: two credit cards and a
    brokerage account, and the categories the tests below choose."""
    for name, type_, path in (
        ("Card A", "credit_card", CARD_A),
        ("Card B", "credit_card", CARD_B),
        ("Broker", "brokerage", BROKER),
    ):
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    for name, type_, path in (
        ("Clothing", "category_expense", CLOTHING),
        ("Pets", "category_expense", "expenses.pets"),
        ("Services", "category_expense", "expenses.services"),
        ("Uncategorized income", "category_income", "income.uncategorized"),
        ("Refunds", "category_income", REFUNDS),
        ("Dividends", "category_income", DIVIDENDS),
    ):
        resp = admin_client.post("/categories", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text


def _entry(
    client: TestClient,
    payee: str,
    category: str,
    *,
    account: str = "assets.checking",
    amount: str = "-20.00",
    days_ago: int = 0,
    status: str = "posted",
) -> str:
    resp = client.post(
        "/transactions",
        json={
            "account": account,
            "category": category,
            "amount": amount,
            "date": (today() - timedelta(days=days_ago)).isoformat(),
            "payee": payee,
            "status": status,
        },
    )
    assert resp.status_code == 201, resp.text
    tx_id: str = resp.json()["id"]
    return tx_id


def _next_row(
    client: TestClient, payee: str, *, account: str = "assets.checking", amount: str = "-20.00"
) -> str:
    """A new pending row of ``payee``, uncategorized, after one categorize
    pass (no provider): the category payee memory gave it, or the
    placeholder of its sign."""
    placeholder = "income.uncategorized" if amount[0] != "-" else "expenses.uncategorized"
    tx_id = _entry(client, payee, placeholder, account=account, amount=amount, status="pending")
    client.post("/categorize/run")
    category: str = client.get(f"/transactions/{tx_id}").json()["category_path"]
    return category


class TestPayeeMemoryIsTheLastChoice:
    def test_dividends_on_a_brokerage_never_categorize_a_checking_debit(
        self, accounts: None, client: TestClient
    ) -> None:
        """Acceptance 1: a payee that carries dividends inside a brokerage
        account gives a contribution on checking nothing (no row of its own
        account, none on another checking account): it goes on to the AI or
        stays uncategorized."""
        for days_ago in (90, 60, 30):
            _entry(client, "Broker", DIVIDENDS, account=BROKER, amount="12.00", days_ago=days_ago)
        # Money out on the brokerage too, so only the account type keeps it
        # from the checking debit.
        _entry(client, "Broker", "expenses.services", account=BROKER, amount="-5.00", days_ago=10)
        assert _next_row(client, "Broker", amount="-500.00") == "expenses.uncategorized"
        # On the brokerage account itself the dividends are remembered.
        assert _next_row(client, "Broker", account=BROKER, amount="12.00") == DIVIDENDS

    def test_a_correction_of_the_latest_row_sticks(
        self, accounts: None, client: TestClient
    ) -> None:
        """Acceptance 2: one corrected row beats any number of earlier ones."""
        rows = [
            _entry(client, "Example P2P", "expenses.services", days_ago=days)
            for days in (50, 40, 30, 20, 10)
        ]
        resp = client.patch(f"/transactions/{rows[-1]}", json={"category": "expenses.pets"})
        assert resp.status_code == 200, resp.text
        assert _next_row(client, "Example P2P") == "expenses.pets"

    def test_a_correction_of_an_older_row_wins_over_a_newer_untouched_row(
        self, accounts: None, client: TestClient
    ) -> None:
        """Acceptance 2: the category most recently SET counts, not the row
        with the latest date: a correction made today to last month's row is
        the latest choice."""
        older = _entry(client, "Example P2P", "expenses.services", days_ago=30)
        _entry(client, "Example P2P", "expenses.services", days_ago=5)
        resp = client.patch(f"/transactions/{older}", json={"category": "expenses.pets"})
        assert resp.status_code == 200, resp.text
        assert _next_row(client, "Example P2P") == "expenses.pets"

    def test_a_refund_learns_only_from_earlier_refunds(
        self, accounts: None, client: TestClient
    ) -> None:
        """Acceptance 3: money in and money out of one payee on one account
        are remembered apart."""
        for days_ago in (40, 30, 20):
            _entry(client, "Example Store", CLOTHING, days_ago=days_ago)
        assert _next_row(client, "Example Store", amount="15.00") == "income.uncategorized"
        _entry(client, "Example Store", REFUNDS, amount="15.00", days_ago=10)
        assert _next_row(client, "Example Store", amount="15.00") == REFUNDS
        # The purchases still remember their own category.
        assert _next_row(client, "Example Store") == CLOTHING

    def test_a_new_card_learns_from_another_card_not_from_checking(
        self, accounts: None, client: TestClient
    ) -> None:
        """Acceptance 4: with no history on its own account, a row takes the
        last choice on another account of the same type."""
        # The card's row first: checking's rows are the newer choices, so only
        # the account type keeps them out.
        _entry(client, "Example Cafe", "expenses.dining", account=CARD_A, days_ago=40)
        _entry(client, "Example Cafe", "expenses.groceries", days_ago=30)
        _entry(client, "Example Cafe", "expenses.groceries", days_ago=20)
        assert _next_row(client, "Example Cafe", account=CARD_B) == "expenses.dining"

    def test_the_rows_own_account_comes_before_its_type(
        self, accounts: None, client: TestClient
    ) -> None:
        _entry(client, "Example Cafe", "expenses.groceries", account=CARD_B, days_ago=40)
        _entry(client, "Example Cafe", "expenses.dining", account=CARD_A, days_ago=5)
        assert _next_row(client, "Example Cafe", account=CARD_B) == "expenses.groceries"
        assert _next_row(client, "Example Cafe", account=CARD_A) == "expenses.dining"

    def test_the_alias_group_still_pools_renamed_payees(
        self, accounts: None, client: TestClient
    ) -> None:
        """A retroactive rename points a raw payee at a friendly one: the
        raw payee's rows are the friendly payee's memory (#174)."""
        import purser.db
        from purser import ledger
        from purser import rules as rules_service

        _entry(client, "EXAMPLE CAFE 0042", "expenses.dining", days_ago=10)
        with purser.db.get_sessionmaker()() as session:
            raw = ledger.resolve_payee(session, "EXAMPLE CAFE 0042")
            friendly = ledger.resolve_payee(session, "Example Cafe")
            rules_service.alias_payee(session, source_id=raw.id, target_id=friendly.id, token=None)
            session.commit()
        assert _next_row(client, "Example Cafe") == "expenses.dining"

    def test_a_file_import_asks_memory_for_each_rows_account_and_learns_within_the_run(
        self, accounts: None, client: TestClient
    ) -> None:
        """A file row with no category takes payee memory for its own account
        (the file importers pass the row's account and sign). Rows of the same
        run are memory too, as they were before: they are written in file
        order, so a later row learns from an earlier one, and now one is
        enough."""
        _entry(client, "Example Cafe", "expenses.dining", account=CARD_A, days_ago=400)
        qif = (
            "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
            "D1/5'25\nT-30.00\nPExample Grocer\nLGroceries\n^\n"
            "D1/12'25\nT-31.00\nPExample Grocer\n^\n"
            "D1/19'25\nT-12.00\nPExample Cafe\n^\n"
        )
        resp = client.post(
            "/import/qif", json={"content": qif, "account_map": {"Checking": "assets.checking"}}
        )
        assert resp.status_code == 200, resp.text
        rows = client.get(
            "/transactions", params={"account": "assets.checking", "status": ["posted"]}
        ).json()["items"]
        by_amount = {Decimal(r["amount"]): r["category_path"] for r in rows}
        assert by_amount[Decimal("-31.00")] == "expenses.groceries"
        # The card's choice is not checking's memory.
        assert by_amount[Decimal("-12.00")] == "expenses.uncategorized"

    def _import_checking(self, client: TestClient, day: date, category: str) -> None:
        """One file row of "Example P2P" on checking, dated ``day``."""
        qif = (
            "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
            f"D{day.month}/{day.day}'{day.year % 100:02d}\nT-20.00\nPExample P2P\nL{category}\n^\n"
        )
        resp = client.post(
            "/import/qif", json={"content": qif, "account_map": {"Checking": "assets.checking"}}
        )
        assert resp.status_code == 200, resp.text

    def test_older_history_imported_later_does_not_outrank_a_correction(
        self, accounts: None, client: TestClient
    ) -> None:
        """A file row nobody has corrected has no known set time: it counts
        by its date, so history imported after a person's correction (feed
        first, Quicken history after) does not become the latest choice."""
        row = _entry(client, "Example P2P", "expenses.services", days_ago=20)
        resp = client.patch(f"/transactions/{row}", json={"category": "expenses.pets"})
        assert resp.status_code == 200, resp.text
        self._import_checking(client, today() - timedelta(days=400), "Groceries")
        assert _next_row(client, "Example P2P") == "expenses.pets"

    def test_a_file_row_dated_after_a_correction_counts_by_its_date(
        self, accounts: None, client: TestClient
    ) -> None:
        """The file row is imported BEFORE the correction, so by creation
        time the correction is the later choice; by its date (after the
        correction) the file row is. Only the date reading passes."""
        row = _entry(client, "Example P2P", "expenses.services", days_ago=20)
        self._import_checking(client, today() + timedelta(days=2), "Groceries")
        resp = client.patch(f"/transactions/{row}", json={"category": "expenses.pets"})
        assert resp.status_code == 200, resp.text
        assert _next_row(client, "Example P2P") == "expenses.groceries"
