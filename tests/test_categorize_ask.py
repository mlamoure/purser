"""What AI categorization sends, and when (issue #776, DESIGN §11.1, decision
161): the daily limit on the automatic pass, the record that keeps a row from
being asked twice with one model, and the on-request route that asks the
model about chosen transactions (REST ``POST /categorize/ask``, MCP
``recategorize_with_ai``).

No test reaches a provider: every httpx client Purser opens is routed to
``Provider`` below. Synthetic data only.
"""

import json
import re
import uuid
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

import purser.config
from purser import appsettings, categorize, crypto, ledger
from purser.core import ledger as core
from purser.feed import trueup
from tests.conftest import PinnedClock, today
from tests.test_brokerage_trades import _deposit, _feed_broker, _fetch, _sf, _snapshot
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_mcp import live_server as live_server

CHECKING = "assets.checking"
SAVINGS = "assets.savings"
UNCATEGORIZED = "expenses.uncategorized"
DINING = "expenses.dining"
GROCERIES = "expenses.groceries"
MODEL = "model-a"


def _reply(category: str, confidence: float) -> str:
    return json.dumps({"category": category, "confidence": confidence})


class Provider:
    """The fake provider: it answers every request with ``reply`` (a string,
    or a function of the prompt's payee) and keeps the prompts it was sent.
    ``status`` other than 200 is a provider failure."""

    def __init__(self) -> None:
        self.reply: str | Callable[[str], str] = _reply(GROCERIES, 0.9)
        self.status = 200
        self.fail_for: set[str] = set()
        self.prompts: list[str] = []
        self.failed = 0
        # Called with the payee while a request is on the wire (#872, #935).
        self.during: Callable[[str], None] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][0]["content"]
        payee = _payee_of(prompt)
        if self.status != 200 or payee in self.fail_for:
            self.failed += 1
            return httpx.Response(500 if self.status == 200 else self.status)
        self.prompts.append(prompt)
        if self.during is not None:
            self.during(payee)
        reply = self.reply(payee) if callable(self.reply) else self.reply
        if request.url.host == "api.anthropic.com":
            return httpx.Response(200, json={"content": [{"text": reply}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    @property
    def payees(self) -> list[str]:
        return [_payee_of(prompt) for prompt in self.prompts]


def _payee_of(prompt: str) -> str:
    found = re.search(r"^Payee: (.*)$", prompt, re.MULTILINE)
    assert found is not None
    return found.group(1)


@pytest.fixture(autouse=True)
def _fresh_settings() -> Iterator[None]:
    yield
    purser.config.get_settings.cache_clear()
    appsettings.invalidate()


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Provider:
    """Route every httpx.Client Purser opens to one fake provider."""
    fake = Provider()
    real_client = httpx.Client

    def patched(*args: object, **kwargs: object) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(fake)
        return real_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "Client", patched)
    return fake


def _ai(
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider: str = "openai",
    model: str | None = MODEL,
    limit: int | None = None,
) -> None:
    """Configure AI categorization through the environment."""
    monkeypatch.setenv("PURSER_AI_PROVIDER", provider)
    if model is None:
        monkeypatch.delenv("PURSER_AI_MODEL", raising=False)
    else:
        monkeypatch.setenv("PURSER_AI_MODEL", model)
    # Derived, never pasted (CLAUDE.md: no provider-shaped secret literals).
    monkeypatch.setenv("PURSER_AI_API_KEY", "test-" + "key-" + "0" * 8)
    if limit is not None:
        monkeypatch.setenv("PURSER_AI_DAILY_LIMIT", str(limit))
    purser.config.get_settings.cache_clear()


@pytest.fixture
def book(admin_client: TestClient) -> dict[str, str]:
    """Two accounts and three categories; ids by path."""
    ids: dict[str, str] = {}
    for name, type_, path in [("Checking", "checking", CHECKING), ("Reserve", "savings", SAVINGS)]:
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
        ids[path] = resp.json()["id"]
    for name, path in [
        ("Uncategorized", UNCATEGORIZED),
        ("Dining", DINING),
        ("Groceries", GROCERIES),
    ]:
        resp = admin_client.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )
        assert resp.status_code == 201, resp.text
        ids[path] = resp.json()["id"]
    return ids


def _row(
    client: TestClient,
    payee: str,
    *,
    category: str = UNCATEGORIZED,
    status: str = "pending",
    on: date | None = None,
    amount: str = "-25.00",
    account: str = CHECKING,
) -> str:
    resp = client.post(
        "/transactions",
        json={
            "account": account,
            "category": category,
            "amount": amount,
            "date": (on or today()).isoformat(),
            "payee": payee,
            "status": status,
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _run(client: TestClient) -> dict[str, int]:
    resp = client.post("/categorize/run")
    assert resp.status_code == 200, resp.text
    stats: dict[str, int] = resp.json()
    return stats


def _ask(client: TestClient, ids: list[str], **body: Any) -> dict[str, Any]:
    resp = client.post("/categorize/ask", json={"transaction_ids": ids, **body})
    assert resp.status_code == 200, resp.text
    out: dict[str, Any] = resp.json()
    return out


def _category(client: TestClient, tx_id: str) -> str | None:
    path: str | None = client.get(f"/transactions/{tx_id}").json()["category_path"]
    return path


def _asks(engine: Engine) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT transaction_id::text AS transaction_id, ledger_day, provider, model,"
                " trigger, outcome, suggested_path, confidence"
                " FROM ai_category_asks ORDER BY asked_at, id"
            )
        ).mappings()
        return [dict(row) for row in rows]


def _audits(engine: Engine, action: str) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT entity_id::text AS entity_id, before_after_enc FROM audit_log"
                " WHERE action = :action AND kind = 'change' ORDER BY at, id"
            ),
            {"action": action},
        ).all()
    return [
        {"entity_id": row.entity_id, **json.loads(crypto.decrypt(bytes(row.before_after_enc)))}
        for row in rows
    ]


# --------------------------------------------------------------------------
# The setting
# --------------------------------------------------------------------------


class TestDailyLimitSetting:
    def test_default_and_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert purser.config.Settings().ai_daily_limit == 200
        monkeypatch.setenv("PURSER_AI_DAILY_LIMIT", "35")
        assert purser.config.Settings().ai_daily_limit == 35
        for bad in ("-1", "10001"):
            monkeypatch.setenv("PURSER_AI_DAILY_LIMIT", bad)
            with pytest.raises(ValidationError):
                purser.config.Settings()

    def test_runtime_setting_with_its_range(self, admin_client: TestClient) -> None:
        assert admin_client.get("/config").json()["values"]["ai_daily_limit"] == 200
        for good in (0, 1, 10000):
            resp = admin_client.put("/config", json={"ai_daily_limit": good})
            assert resp.status_code == 200, resp.text
            assert resp.json()["values"]["ai_daily_limit"] == good
        assert "ai_daily_limit" in admin_client.get("/config").json()["overridden"]
        for bad in (-1, 10001, None, 1.5, "many"):
            assert admin_client.put("/config", json={"ai_daily_limit": bad}).status_code == 422
        reset = admin_client.delete("/config/ai_daily_limit")
        assert reset.status_code == 200
        assert reset.json()["values"]["ai_daily_limit"] == 200

    def test_a_change_is_audited(self, admin_client: TestClient, migrated_engine: Engine) -> None:
        admin_client.put("/config", json={"ai_daily_limit": 50})
        (row,) = _audits(migrated_engine, "config.update")
        assert row["after"] == {"ai_daily_limit": 50}


# --------------------------------------------------------------------------
# The automatic pass: the daily limit
# --------------------------------------------------------------------------


class TestDailyLimit:
    def test_the_limit_holds_across_passes_and_resets_on_the_next_ledger_day(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        pinned_clock: PinnedClock,
    ) -> None:
        _ai(monkeypatch, limit=2)
        for n in range(5):
            _row(client, f"Example Shop {n}")

        first = _run(client)
        assert (first["ai"], first["deferred"], first["unresolved"]) == (2, 3, 0)
        assert len(provider.prompts) == 2
        # Any number of passes on the same ledger day send nothing more.
        for _ in range(3):
            again = _run(client)
            assert (again["ai"], again["deferred"]) == (0, 3)
        assert len(provider.prompts) == 2
        status = client.get("/categorize/status").json()
        assert (status["asked_today"], status["remaining_today"]) == (2, 0)

        pinned_clock.advance(timedelta(days=1))
        status = client.get("/categorize/status").json()
        assert (status["asked_today"], status["remaining_today"]) == (0, 2)
        next_day = _run(client)
        assert (next_day["ai"], next_day["deferred"]) == (2, 1)
        assert len(provider.prompts) == 4

    def test_a_row_another_writer_holds_is_deferred_not_refused(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """#824 round 6, item 3: the pass skips a row another writer holds
        (a person matching it) instead of waiting. In the AI tier that skip
        used to record ``refused`` and spend the budget, so the row was
        never asked again. A row that was only busy records nothing, counts
        deferred and is asked at the next pass."""
        from purser import db
        from purser.models import Transaction

        _ai(monkeypatch, limit=5)
        row = _row(client, "Example Shop")
        holder = db.get_sessionmaker()()
        try:
            held = holder.get(Transaction, uuid.UUID(row))
            assert held is not None
            ledger.lock_rows(holder, [held])
            busy = _run(client)
        finally:
            holder.rollback()
            holder.close()
        assert (busy["ai"], busy["deferred"], busy["unresolved"]) == (0, 1, 0)
        # #935: its lock is tried before the provider is asked, so nothing
        # was sent about it either.
        assert provider.prompts == []
        assert _asks(migrated_engine) == []
        assert client.get("/categorize/status").json()["asked_today"] == 0
        assert _category(client, row) == UNCATEGORIZED

        free = _run(client)
        assert (free["ai"], free["deferred"]) == (1, 0)
        assert [ask["outcome"] for ask in _asks(migrated_engine)] == ["applied"]

    def test_zero_sends_nothing_while_rules_and_payee_memory_still_run(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch, limit=0)
        # Accepted history for one payee, a rule for another, nothing for the third.
        for _ in range(2):
            _row(client, "Example Diner", category=DINING, status="posted")
        remembered = _row(client, "Example Diner")
        ruled = _row(client, "Example Grocer")
        unknown = _row(client, "Example Mystery")
        rule = client.post(
            "/rules",
            json={
                "type": "categorize",
                "match_field": "payee",
                "match_mode": "contains",
                "match_text": "example grocer",
                "category_id": book[GROCERIES],
                "activate": True,
            },
        )
        assert rule.status_code == 201, rule.text

        stats = _run(client)
        assert stats == {"rule": 1, "deterministic": 1, "ai": 0, "unresolved": 0, "deferred": 1}
        assert provider.prompts == []
        assert _category(client, remembered) == DINING
        assert _category(client, ruled) == GROCERIES
        assert _category(client, unknown) == UNCATEGORIZED

    def test_newest_rows_are_asked_first(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch, limit=3)
        day = today()
        # Created oldest-looking last, so creation order alone would not do.
        _row(client, "Example Recent", on=day - timedelta(days=1))
        _row(client, "Example Today First", on=day)
        _row(client, "Example Today Second", on=day)
        _row(client, "Example Old Import", on=day - timedelta(days=2000), status="posted")
        _row(client, "Example Last Year", on=day - timedelta(days=400))

        stats = _run(client)
        assert (stats["ai"], stats["deferred"]) == (3, 2)
        # Transaction date first, then creation time (the later-created first).
        assert provider.payees == [
            "Example Today Second",
            "Example Today First",
            "Example Recent",
        ]

    def test_the_scheduled_pass_and_a_manual_run_share_one_budget(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        db_session: Session,
    ) -> None:
        _ai(monkeypatch, limit=3)
        for n in range(5):
            _row(client, f"Example Shop {n}")
        # The post-sync pass is categorize.run with the system actor.
        scheduled = categorize.run(db_session, token=None)
        db_session.commit()
        assert (scheduled["ai"], scheduled["deferred"]) == (3, 2)
        manual = _run(client)
        assert (manual["ai"], manual["deferred"]) == (0, 2)
        assert len(provider.prompts) == 3

    def test_a_pass_that_cannot_take_the_budget_lock_asks_nothing(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """Two passes that overlap must not both spend the day's budget:
        while another pass holds the lock, this one defers its rows."""
        _ai(monkeypatch, limit=5)
        _row(client, "Example Shop")
        with migrated_engine.connect() as other:
            other.execute(
                text("SELECT pg_advisory_xact_lock(:ns, 0)"), {"ns": categorize.AI_ASK_LOCK}
            )
            stats = _run(client)
            other.rollback()
        assert (stats["ai"], stats["deferred"]) == (0, 1)
        assert provider.prompts == []
        assert _run(client)["ai"] == 1

    def test_at_scale_a_limit_of_200_sends_exactly_200_of_5000_rows(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """Years of imported history with no category (#776): the first pass
        sends the limit's worth, newest first, and the day's later passes
        send nothing."""
        _ai(monkeypatch)  # the default limit, 200
        day = today()
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TEMP TABLE seed_rows ON COMMIT DROP AS"
                    " SELECT gen_random_uuid() AS id, g FROM generate_series(0, 4999) AS g"
                )
            )
            # 100 rows a day over 50 days, as pending rows of one account.
            conn.execute(
                text(
                    "INSERT INTO transactions (id, date, status, origin)"
                    " SELECT id, CAST(:day AS date) - (g / 100), 'pending', 'import'"
                    " FROM seed_rows"
                ),
                {"day": day},
            )
            conn.execute(
                text(
                    "INSERT INTO postings (transaction_id, account_id, amount, currency)"
                    " SELECT id, CAST(:account AS uuid), -10.0000, 'USD' FROM seed_rows"
                    " UNION ALL"
                    " SELECT id, CAST(:category AS uuid), 10.0000, 'USD' FROM seed_rows"
                ),
                {"account": book[CHECKING], "category": book[UNCATEGORIZED]},
            )
        status = client.get("/categorize/status").json()
        assert (status["waiting"], status["unplaced"], status["daily_limit"]) == (5000, 0, 200)

        first = _run(client)
        assert first == {
            "rule": 0,
            "deterministic": 0,
            "ai": 200,
            "unresolved": 0,
            "deferred": 4800,
        }
        assert len(provider.prompts) == 200
        second = _run(client)
        assert second == {"rule": 0, "deterministic": 0, "ai": 0, "unresolved": 0, "deferred": 4800}
        assert len(provider.prompts) == 200

        status = client.get("/categorize/status").json()
        assert (status["asked_today"], status["remaining_today"]) == (200, 0)
        assert (status["waiting"], status["unplaced"]) == (4800, 0)
        with migrated_engine.connect() as conn:
            asked_days = set(
                conn.execute(
                    text(
                        "SELECT t.date FROM ai_category_asks a"
                        " JOIN transactions t ON t.id = a.transaction_id"
                    )
                ).scalars()
            )
        # Newest first: the two most recent days hold the 200 newest rows.
        assert asked_days == {day, day - timedelta(days=1)}


# --------------------------------------------------------------------------
# The automatic pass: one ask per row and model
# --------------------------------------------------------------------------


class TestAskMemory:
    def test_a_row_is_asked_once_until_the_model_or_the_provider_changes(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        provider.reply = _reply(GROCERIES, 0.4)  # below the 0.7 floor
        tx_id = _row(client, "Example Vague")

        first = _run(client)
        assert (first["ai"], first["unresolved"], first["deferred"]) == (0, 1, 0)
        assert len(provider.prompts) == 1
        # Later passes do not pay for the same answer again.
        for _ in range(2):
            again = _run(client)
            assert (again["ai"], again["unresolved"], again["deferred"]) == (0, 1, 0)
        assert len(provider.prompts) == 1
        status = client.get("/categorize/status").json()
        assert (status["waiting"], status["unplaced"], status["asked_today"]) == (0, 1, 1)

        # A different model is a different answer: the row is eligible again.
        _ai(monkeypatch, model="model-b")
        assert client.get("/categorize/status").json()["waiting"] == 1
        _run(client)
        assert len(provider.prompts) == 2
        _run(client)
        assert len(provider.prompts) == 2
        # So is a different provider with the same model name.
        _ai(monkeypatch, provider="anthropic", model="model-b")
        _run(client)
        assert len(provider.prompts) == 3

        assert _category(client, tx_id) == UNCATEGORIZED
        assert [
            (a["transaction_id"], a["provider"], a["model"], a["trigger"], a["outcome"])
            for a in _asks(migrated_engine)
        ] == [
            (tx_id, "openai", MODEL, "auto", "below_confidence"),
            (tx_id, "openai", "model-b", "auto", "below_confidence"),
            (tx_id, "anthropic", "model-b", "auto", "below_confidence"),
        ]
        ask = _asks(migrated_engine)[0]
        assert (ask["suggested_path"], ask["confidence"], ask["ledger_day"]) == (
            GROCERIES,
            0.4,
            today(),
        )

    def test_an_unusable_reply_is_an_answer_too(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        provider.reply = _reply("expenses.not_a_category", 0.99)
        _row(client, "Example Vague")
        assert _run(client)["unresolved"] == 1
        assert _run(client)["unresolved"] == 1
        assert len(provider.prompts) == 1
        (ask,) = _asks(migrated_engine)
        assert (ask["outcome"], ask["suggested_path"], ask["confidence"]) == (
            "no_answer",
            None,
            None,
        )

    def test_a_provider_failure_records_and_counts_nothing(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch, limit=2)
        for n in range(3):
            _row(client, f"Example Shop {n}")
        provider.status = 503
        down = _run(client)
        assert (down["ai"], down["unresolved"], down["deferred"]) == (0, 3, 0)
        assert provider.failed == 1  # the latch: one failed call, not one per row
        assert _asks(migrated_engine) == []
        assert _audits(migrated_engine, "categorize.ask") == []
        status = client.get("/categorize/status").json()
        assert (status["asked_today"], status["remaining_today"], status["waiting"]) == (0, 2, 3)

        # The failure spent none of the day's budget.
        provider.status = 200
        up = _run(client)
        assert (up["ai"], up["deferred"]) == (2, 1)

    def test_a_posted_row_is_recorded_against_the_row_that_was_asked(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        tx_id = _row(client, "Example Market", status="posted")
        assert _run(client)["ai"] == 1
        (ask,) = _asks(migrated_engine)
        assert (ask["transaction_id"], ask["trigger"], ask["outcome"]) == (tx_id, "auto", "applied")
        # The category is on the replacement of the reversal+replacement pair.
        (audit_row,) = _audits(migrated_engine, "transaction.categorize")
        assert audit_row["entity_id"] == tx_id
        replacement = audit_row["after"]["replacement_id"]
        assert replacement != tx_id
        assert _category(client, replacement) == GROCERIES
        assert "requested" not in audit_row["after"]
        # Nothing is left to ask, and nothing is asked.
        assert _run(client) == {
            "rule": 0,
            "deterministic": 0,
            "ai": 0,
            "unresolved": 0,
            "deferred": 0,
        }
        assert len(provider.prompts) == 1

    def test_each_ask_has_its_own_audit_row(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """An ask commits as it is made (#872), so its audit row goes with it
        in the same transaction: the record and who asked never part."""
        _ai(monkeypatch, limit=2)
        provider.reply = lambda payee: _reply(GROCERIES, 0.9 if payee.endswith("2") else 0.2)
        ids = [_row(client, f"Example Shop {n}") for n in range(3)]
        _run(client)
        # Newest first: Shop 2 (applied) and Shop 1 (below the floor) were asked.
        rows = _audits(migrated_engine, "categorize.ask")
        assert [(row["entity_id"], row["after"]) for row in rows] == [
            (
                ids[2],
                {
                    "trigger": "auto",
                    "provider": "openai",
                    "model": MODEL,
                    "outcome": "applied",
                    "suggested_category": GROCERIES,
                    "confidence": 0.9,
                },
            ),
            (
                ids[1],
                {
                    "trigger": "auto",
                    "provider": "openai",
                    "model": MODEL,
                    "outcome": "below_confidence",
                    "suggested_category": GROCERIES,
                    "confidence": 0.2,
                },
            ),
        ]
        # A pass that asks nothing writes none.
        _run(client)
        assert len(_audits(migrated_engine, "categorize.ask")) == 2

    def test_the_record_holds_no_payee_description_or_amount(self, migrated_engine: Engine) -> None:
        with migrated_engine.connect() as conn:
            columns = set(
                conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_name = 'ai_category_asks'"
                    )
                ).scalars()
            )
        assert columns == {
            "id",
            "transaction_id",
            "asked_at",
            "ledger_day",
            "provider",
            "model",
            "trigger",
            "outcome",
            "suggested_path",
            "confidence",
            "counted",
            "dry_run",
        }

    def test_a_provider_without_a_model_sends_nothing(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch, model=None)
        _row(client, "Example Shop")
        assert _run(client)["unresolved"] == 1
        assert provider.prompts == [] and _asks(migrated_engine) == []


# --------------------------------------------------------------------------
# No transaction open while the provider answers (#872, #935)
# --------------------------------------------------------------------------


def _barrier_lag(engine: Engine) -> timedelta:
    """How far the MCP events barrier trails ``now()`` as another session
    sees it: zero when no other client transaction is open (#872)."""
    from purser import event_subscriptions

    with Session(engine) as other:
        return event_subscriptions.db_now(other) - event_subscriptions.barrier(other)


def _set_category(engine: Engine, tx_id: str, old: str, new: str) -> None:
    """Another writer recategorizes a pending row and commits."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE postings SET account_id = CAST(:new AS uuid)"
                " WHERE transaction_id = CAST(:tx AS uuid) AND account_id = CAST(:old AS uuid)"
            ),
            {"tx": tx_id, "old": old, "new": new},
        )


class TestNoTransactionWhileAsking:
    def test_an_ask_holds_no_transaction_open_during_a_provider_request(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """#872.1: events/poll and webhook deliveries serve nothing newer
        than the oldest open transaction. An ask of many rows must not hold
        one open while it waits on the provider."""
        _ai(monkeypatch)
        ids = [_row(client, f"Example Shop {n}") for n in range(3)]
        lags: list[timedelta] = []
        provider.during = lambda _payee: lags.append(_barrier_lag(migrated_engine))
        out = _ask(client, ids)
        assert out["counts"]["changed"] == 3
        assert lags == [timedelta(0)] * 3
        assert [a["outcome"] for a in _asks(migrated_engine)] == ["applied"] * 3

    def test_the_automatic_pass_holds_no_transaction_open_during_a_provider_request(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        for _ in range(2):
            _row(client, "Example Diner", category=DINING, status="posted")
        for n in range(3):
            _row(client, f"Example Shop {n}")
        # Created last, so newest first it comes first: payee memory places
        # it, a write, before the model is asked about the rest.
        remembered = _row(client, "Example Diner")
        lags: list[timedelta] = []
        provider.during = lambda _payee: lags.append(_barrier_lag(migrated_engine))
        stats = _run(client)
        assert (stats["deterministic"], stats["ai"]) == (1, 3)
        assert lags == [timedelta(0)] * 3
        assert _category(client, remembered) == DINING

    def test_the_pass_does_not_overwrite_a_category_set_while_it_asked_about_another_row(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """Review of #1060: the pass commits around each request, so a row
        it reaches later may have been categorized by a person meanwhile.
        Neither a rule nor payee memory may write over that category."""
        _ai(monkeypatch)
        # Older rows the rule and payee memory would place; the pass reaches
        # them after it has asked the model about the newer row.
        ruled = _row(client, "Example Grocer", on=today() - timedelta(days=3))
        for _ in range(2):
            _row(client, "Example Diner", category=DINING, status="posted")
        remembered = _row(client, "Example Diner", on=today() - timedelta(days=3))
        rule = client.post(
            "/rules",
            json={
                "type": "categorize",
                "match_field": "payee",
                "match_mode": "contains",
                "match_text": "example grocer",
                "category_id": book[GROCERIES],
                "activate": True,
            },
        )
        assert rule.status_code == 201, rule.text
        _row(client, "Example Shop")

        def person_categorizes(_payee: str) -> None:
            # Each to a category its tier would not have chosen.
            _set_category(migrated_engine, ruled, book[UNCATEGORIZED], book[DINING])
            _set_category(migrated_engine, remembered, book[UNCATEGORIZED], book[GROCERIES])

        provider.during = person_categorizes
        stats = _run(client)
        assert len(provider.prompts) == 1
        assert (stats["rule"], stats["deterministic"]) == (0, 0)
        assert _category(client, ruled) == DINING
        assert _category(client, remembered) == GROCERIES

    def test_a_pass_that_fails_part_way_keeps_its_asks_counted(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
        db_session: Session,
    ) -> None:
        """#872.2: an error after some answers no longer rolls their records
        back, so the day's count is true and the answered rows are not paid
        for again."""
        _ai(monkeypatch, limit=5)
        for n in range(4):
            _row(client, f"Example Shop {n}")
        real_judge = categorize._judge
        judged: list[int] = []

        def judge_then_fail(*args: Any, **kwargs: Any) -> Any:
            judged.append(1)
            if len(judged) == 3:
                raise RuntimeError("synthetic failure after two answers")
            return real_judge(*args, **kwargs)

        monkeypatch.setattr(categorize, "_judge", judge_then_fail)
        with pytest.raises(RuntimeError):
            categorize.run(db_session, token=None)
        db_session.rollback()
        assert len(provider.prompts) == 3
        assert [(a["trigger"], a["outcome"]) for a in _asks(migrated_engine)] == [
            ("auto", "applied"),
            ("auto", "applied"),
        ]
        status = client.get("/categorize/status").json()
        assert (status["asked_today"], status["remaining_today"]) == (2, 3)
        assert [row["after"]["outcome"] for row in _audits(migrated_engine, "categorize.ask")] == [
            "applied",
            "applied",
        ]

        monkeypatch.setattr(categorize, "_judge", real_judge)
        stats = _run(client)
        # The two answered rows are not asked again; the other two are.
        assert (stats["ai"], stats["deferred"]) == (2, 0)
        assert len(provider.prompts) == 5
        assert client.get("/categorize/status").json()["asked_today"] == 4

    def test_a_row_that_becomes_busy_while_the_provider_answers_is_counted(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """#935: every request that is made counts against the day. A row
        another writer took while the request was on the wire keeps its
        state; the answer is recorded as refused and is not asked again."""
        from purser import db
        from purser.models import Transaction

        _ai(monkeypatch, limit=5)
        row = _row(client, "Example Shop")
        holder = db.get_sessionmaker()()

        def take(_payee: str) -> None:
            held = holder.get(Transaction, uuid.UUID(row))
            assert held is not None
            ledger.lock_rows(holder, [held])

        provider.during = take
        try:
            stats = _run(client)
        finally:
            holder.rollback()
            holder.close()
        assert (stats["ai"], stats["unresolved"], stats["deferred"]) == (0, 1, 0)
        assert [a["outcome"] for a in _asks(migrated_engine)] == ["refused"]
        assert client.get("/categorize/status").json()["asked_today"] == 1
        assert _category(client, row) == UNCATEGORIZED
        provider.during = None
        assert _run(client)["unresolved"] == 1
        assert len(provider.prompts) == 1

    def test_the_pass_does_not_overwrite_a_row_changed_while_the_provider_answers(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        row = _row(client, "Example Shop")
        provider.during = lambda _payee: _set_category(
            migrated_engine, row, book[UNCATEGORIZED], book[DINING]
        )
        stats = _run(client)
        assert (stats["ai"], stats["unresolved"]) == (0, 1)
        assert _category(client, row) == DINING
        assert [a["outcome"] for a in _asks(migrated_engine)] == ["refused"]
        assert _audits(migrated_engine, "transaction.categorize") == []

    def test_an_ask_does_not_overwrite_a_row_changed_while_the_provider_answers(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        changed = _row(client, "Example Shop")
        steady = _row(client, "Example Market")
        provider.during = lambda payee: (
            _set_category(migrated_engine, changed, book[UNCATEGORIZED], book[DINING])
            if payee == "Example Shop"
            else None
        )
        out = _ask(client, [changed, steady])
        assert [r["outcome"] for r in out["results"]] == ["refused", "changed"]
        assert "changed while" in out["results"][0]["reason"]
        assert _category(client, changed) == DINING
        assert _category(client, steady) == GROCERIES
        assert [a["outcome"] for a in _asks(migrated_engine)] == ["refused", "applied"]


# --------------------------------------------------------------------------
# GET /categorize/status
# --------------------------------------------------------------------------


class TestStatus:
    def test_limit_asked_remaining_waiting_and_unplaced(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch, limit=3)
        provider.reply = lambda payee: _reply(GROCERIES, 0.9 if "Clear" in payee else 0.3)
        _row(client, "Example Clear One")
        _row(client, "Example Vague One")
        _row(client, "Example Vague Two")
        _row(client, "Example Later", on=today() - timedelta(days=30))
        _row(client, "Example Categorized", category=DINING)  # never waiting
        before = client.get("/categorize/status").json()
        assert before == {
            "provider": "openai",
            "model": MODEL,
            "configured": True,
            "daily_limit": 3,
            "asked_today": 0,
            "remaining_today": 3,
            "waiting": 4,
            "unplaced": 0,
        }
        _run(client)
        after = client.get("/categorize/status").json()
        assert (after["asked_today"], after["remaining_today"]) == (3, 0)
        assert (after["waiting"], after["unplaced"]) == (1, 2)

    def test_a_read_token_may_read_it(self, book: dict[str, str], admin_client: TestClient) -> None:
        token = admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()
        admin_client.cookies.clear()
        resp = admin_client.get(
            "/categorize/status", headers={"Authorization": f"Bearer {token['token']}"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["daily_limit"] == 200


# --------------------------------------------------------------------------
# On request: POST /categorize/ask
# --------------------------------------------------------------------------


class TestAskOnRequest:
    def test_a_pending_row_without_a_category_is_changed_in_place(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        tx_id = _row(client, "Example Market")
        out = _ask(client, [tx_id])
        assert out["provider"] == "openai" and out["model"] == MODEL
        assert (out["dry_run"], out["asked"]) == (False, 1)
        assert out["counts"]["changed"] == 1
        assert out["results"] == [
            {
                "transaction_id": tx_id,
                "outcome": "changed",
                "old_category": UNCATEGORIZED,
                "new_category": GROCERIES,
                "confidence": 0.9,
                "current_id": tx_id,
            }
        ]
        assert _category(client, tx_id) == GROCERIES
        # Audited with provenance that says it was requested.
        (row,) = _audits(migrated_engine, "transaction.categorize")
        assert row["entity_id"] == tx_id
        assert row["before"] == {"category": UNCATEGORIZED}
        assert row["after"] == {
            "category": GROCERIES,
            "source": "ai",
            "model": MODEL,
            "provider": "openai",
            "confidence": 0.9,
            "requested": True,
        }
        (call,) = _audits(migrated_engine, "categorize.ask")
        assert call["entity_id"] == tx_id
        assert call["after"] == {
            "trigger": "request",
            "provider": "openai",
            "model": MODEL,
            "outcome": "applied",
            "suggested_category": GROCERIES,
            "confidence": 0.9,
        }
        (ask,) = _asks(migrated_engine)
        assert (ask["transaction_id"], ask["trigger"], ask["outcome"]) == (
            tx_id,
            "request",
            "applied",
        )
        # The register's provenance badge reads it as an AI category.
        listed = client.get("/transactions", params={"with_category_provenance": "true"}).json()
        assert [t["category_source"] for t in listed["items"] if t["id"] == tx_id] == ["ai"]

    def test_a_posted_row_that_has_a_category_becomes_a_reversal_and_a_replacement(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        tx_id = _row(client, "Example Market", category=DINING, status="posted")
        (result,) = _ask(client, [tx_id])["results"]
        assert (result["outcome"], result["old_category"], result["new_category"]) == (
            "changed",
            DINING,
            GROCERIES,
        )
        replacement = result["current_id"]
        assert replacement != tx_id
        now_row = client.get(f"/transactions/{replacement}").json()
        assert (now_row["category_path"], now_row["status"], now_row["origin"]) == (
            GROCERIES,
            "posted",
            "rule",
        )
        assert now_row["amount"] == "-25.0000"
        # The posted original is untouched; a reversal stands between them.
        assert _category(client, tx_id) == DINING
        with migrated_engine.connect() as conn:
            reversal = conn.execute(
                text("SELECT id::text FROM transactions WHERE reverses_id = :id"), {"id": tx_id}
            ).scalar_one()
            chained = conn.execute(
                text("SELECT reverses_id::text FROM transactions WHERE id = :id"),
                {"id": replacement},
            ).scalar_one()
        assert chained == reversal
        (row,) = _audits(migrated_engine, "transaction.categorize")
        assert row["entity_id"] == tx_id
        assert row["after"]["requested"] is True and row["after"]["source"] == "ai"
        assert row["after"]["replacement_id"] == replacement
        # The ask is on record against the row that was asked.
        (ask,) = _asks(migrated_engine)
        assert (ask["transaction_id"], ask["outcome"]) == (tx_id, "applied")
        # The original is no longer the current row: asking about it again is skipped.
        (again,) = _ask(client, [tx_id])["results"]
        assert again["outcome"] == "skipped" and "replaced" in again["reason"]

    def test_unchanged_when_the_model_agrees(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        provider.reply = _reply(GROCERIES, 0.3)  # agreement needs no confidence
        tx_id = _row(client, "Example Market", category=GROCERIES, status="posted")
        out = _ask(client, [tx_id])
        assert out["results"] == [
            {
                "transaction_id": tx_id,
                "outcome": "unchanged",
                "category": GROCERIES,
                "confidence": 0.3,
            }
        ]
        assert _audits(migrated_engine, "transaction.categorize") == []
        (ask,) = _asks(migrated_engine)
        assert (ask["outcome"], ask["suggested_path"]) == ("unchanged", GROCERIES)

    def test_below_confidence_writes_no_category(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        provider.reply = _reply(GROCERIES, 0.55)
        tx_id = _row(client, "Example Market", category=DINING)
        out = _ask(client, [tx_id])
        assert out["results"] == [
            {
                "transaction_id": tx_id,
                "outcome": "below_confidence",
                "category": DINING,
                "suggested_category": GROCERIES,
                "confidence": 0.55,
                "threshold": 0.7,
            }
        ]
        assert _category(client, tx_id) == DINING
        assert _audits(migrated_engine, "transaction.categorize") == []
        assert [a["outcome"] for a in _asks(migrated_engine)] == ["below_confidence"]

    def test_an_account_answer_needs_the_higher_bar(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        tx_id = _row(client, "Example Transfer", category=DINING)
        provider.reply = _reply(f"[{SAVINGS}]", 0.8)  # above 0.7, below 0.85
        (held,) = _ask(client, [tx_id])["results"]
        assert (held["outcome"], held["threshold"]) == ("below_confidence", 0.85)
        assert client.get(f"/transactions/{tx_id}").json()["is_transfer"] is False

        provider.reply = _reply(f"[{SAVINGS}]", 0.9)
        (moved,) = _ask(client, [tx_id])["results"]
        assert (moved["outcome"], moved["old_category"], moved["new_category"]) == (
            "changed",
            DINING,
            f"[{SAVINGS}]",
        )
        row = client.get(f"/transactions/{moved['current_id']}").json()
        assert row["is_transfer"] is True and row["transfer_account_path"] == SAVINGS
        # The row's own account is never offered as a transfer target.
        assert f"[{CHECKING}]" not in provider.prompts[-1]
        assert f"[{SAVINGS}]" in provider.prompts[-1]

    def test_the_floor_setting_moves_the_bar(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        monkeypatch.setenv("PURSER_AI_MIN_CONFIDENCE", "0.95")
        purser.config.get_settings.cache_clear()
        tx_id = _row(client, "Example Market")
        (result,) = _ask(client, [tx_id])["results"]
        assert (result["outcome"], result["threshold"]) == ("below_confidence", 0.95)

    def test_no_answer_when_the_reply_is_unusable(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        provider.reply = "I would rather not say."
        tx_id = _row(client, "Example Market", category=DINING)
        out = _ask(client, [tx_id])
        assert out["results"] == [
            {"transaction_id": tx_id, "outcome": "no_answer", "category": DINING}
        ]
        assert [a["outcome"] for a in _asks(migrated_engine)] == ["no_answer"]

    def test_an_answer_in_another_currency_is_refused(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        resp = client.post(
            "/categories",
            json={
                "name": "Euro Dining",
                "type": "category_expense",
                "path": "expenses.euro_dining",
                "currency": "EUR",
            },
        )
        assert resp.status_code == 201, resp.text
        provider.reply = _reply("expenses.euro_dining", 0.95)
        tx_id = _row(client, "Example Bistro", category=DINING)
        (result,) = _ask(client, [tx_id])["results"]
        assert result["outcome"] == "refused"
        assert result["suggested_category"] == "expenses.euro_dining"
        assert "currency" in result["reason"]
        assert _category(client, tx_id) == DINING
        assert [a["outcome"] for a in _asks(migrated_engine)] == ["refused"]

    def test_dry_run_changes_nothing_and_records_what_was_sent(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        pending = _row(client, "Example Market")
        posted = _row(client, "Example Grocer", category=DINING, status="posted")
        out = _ask(client, [pending, posted], dry_run=True)
        assert (out["dry_run"], out["asked"]) == (True, 2)
        assert out["results"] == [
            {
                "transaction_id": pending,
                "outcome": "changed",
                "old_category": UNCATEGORIZED,
                "new_category": GROCERIES,
                "confidence": 0.9,
            },
            {
                "transaction_id": posted,
                "outcome": "changed",
                "old_category": DINING,
                "new_category": GROCERIES,
                "confidence": 0.9,
            },
        ]
        assert len(provider.prompts) == 2
        # No category changed: no correction pair, no audit row for a change.
        assert _category(client, pending) == UNCATEGORIZED
        assert _category(client, posted) == DINING
        assert _audits(migrated_engine, "transaction.categorize") == []
        with migrated_engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM transactions")).scalar_one() == 2
        # What was sent is on record, marked a dry run (#876); a person in
        # the web app is not counted.
        assert _counted_asks(migrated_engine) == [
            (pending, "request", False, True),
            (posted, "request", False, True),
        ]
        assert [row["entity_id"] for row in _audits(migrated_engine, "categorize.ask")] == [
            pending,
            posted,
        ]
        # The automatic pass still treats the row as never asked.
        assert client.get("/categorize/status").json()["waiting"] == 1

    def test_it_is_not_held_to_the_daily_limit_and_does_not_spend_it(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch, limit=0)
        ids = [_row(client, f"Example Shop {n}") for n in range(3)]
        assert _run(client)["deferred"] == 3 and provider.prompts == []
        out = _ask(client, ids)
        assert out["counts"]["changed"] == 3 and len(provider.prompts) == 3
        status = client.get("/categorize/status").json()
        assert (status["asked_today"], status["remaining_today"]) == (0, 0)

    def test_an_ask_on_request_is_remembered_by_the_automatic_pass(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        provider.reply = _reply(GROCERIES, 0.2)
        tx_id = _row(client, "Example Vague")
        assert _ask(client, [tx_id])["results"][0]["outcome"] == "below_confidence"
        stats = _run(client)
        assert (stats["ai"], stats["unresolved"]) == (0, 1)
        assert len(provider.prompts) == 1

    def test_a_provider_failure_ends_the_call_and_reports_what_was_done(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        first = _row(client, "Example One")
        second = _row(client, "Example Two")
        third = _row(client, "Example Three")
        provider.fail_for = {"Example Two"}
        out = _ask(client, [first, second, third])
        assert out["asked"] == 1
        assert out["provider_error"] == "provider returned HTTP 500"
        assert [r["outcome"] for r in out["results"]] == ["changed", "not_asked", "not_asked"]
        assert "HTTP 500" in out["results"][1]["reason"]
        assert out["counts"]["changed"] == 1 and out["counts"]["not_asked"] == 2
        assert provider.failed == 1  # the third row was never sent
        # What was done before the failure is kept, and only that is recorded.
        assert _category(client, first) == GROCERIES
        assert _category(client, second) == UNCATEGORIZED
        assert [a["transaction_id"] for a in _asks(migrated_engine)] == [first]

    def test_refused_without_a_provider_or_a_model(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        tx_id = _row(client, "Example Market")
        resp = client.post("/categorize/ask", json={"transaction_ids": [tx_id]})
        assert resp.status_code == 422
        assert "no provider is configured" in resp.json()["detail"]
        _ai(monkeypatch, model=None)
        resp = client.post("/categorize/ask", json={"transaction_ids": [tx_id]})
        assert resp.status_code == 422
        assert "no model" in resp.json()["detail"]
        assert provider.prompts == []

    def test_one_to_a_hundred_transactions_a_call(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        unknown = [str(uuid.uuid4()) for _ in range(101)]
        assert client.post("/categorize/ask", json={"transaction_ids": []}).status_code == 422
        assert client.post("/categorize/ask", json={"transaction_ids": unknown}).status_code == 422
        assert client.post("/categorize/ask", json={"transaction_ids": ["nope"]}).status_code == 422
        assert (
            client.post(
                "/categorize/ask", json={"transaction_ids": unknown[:1], "extra": True}
            ).status_code
            == 422
        )
        out = _ask(client, unknown[:100])
        assert out["counts"]["skipped"] == 100 and out["asked"] == 0
        # The service holds the same bound for every caller.
        with purser.db.get_sessionmaker()() as session:
            with pytest.raises(ledger.LedgerError, match="at most 100"):
                categorize.ask(session, transaction_ids=unknown, token=None, limited=False)
            with pytest.raises(ledger.LedgerError, match="at least one"):
                categorize.ask(session, transaction_ids=[], token=None, limited=False)
        assert provider.prompts == []

    def test_a_repeated_id_is_asked_once(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        tx_id = _row(client, "Example Market")
        out = _ask(client, [tx_id, tx_id])
        assert len(out["results"]) == 1 and len(provider.prompts) == 1

    def test_write_scope_is_required(
        self, book: dict[str, str], admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ai(monkeypatch)
        tokens = {
            name: admin_client.post("/tokens", json={"name": name, "scopes": scopes}).json()[
                "token"
            ]
            for name, scopes in [("reader", ["read"]), ("writer", ["read", "write"])]
        }
        admin_client.cookies.clear()
        body = {"transaction_ids": [str(uuid.uuid4())]}
        assert admin_client.post("/categorize/ask", json=body).status_code == 401
        denied = admin_client.post(
            "/categorize/ask", json=body, headers={"Authorization": f"Bearer {tokens['reader']}"}
        )
        assert denied.status_code == 403
        allowed = admin_client.post(
            "/categorize/ask", json=body, headers={"Authorization": f"Bearer {tokens['writer']}"}
        )
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["results"][0]["outcome"] == "skipped"


# The confidence as it appears in the reply's JSON text (#799). Python's json
# accepts NaN and Infinity, so a model can send them; NaN compares false with
# every floor, which is how it used to pass.
NOT_A_CONFIDENCE = {
    "nan": "NaN",
    "infinity": "Infinity",
    "negative": "-0.5",
    "above_one": "5",
    "percent": "95",
    "string_nan": '"NaN"',
    "string_percent": '"95"',
    "string_word": '"high"',
}
ANSWERS = {"category": GROCERIES, "account": f"[{SAVINGS}]"}


class TestConfidenceOutOfRange:
    """A confidence that is not a finite number from 0 to 1 makes the reply no
    answer (#799, DESIGN §11.1): nothing is applied, the row keeps what it
    had, and the ask record holds no confidence, never one outside 0..1."""

    @pytest.mark.parametrize("answer", list(ANSWERS.values()), ids=list(ANSWERS))
    @pytest.mark.parametrize(
        "confidence", list(NOT_A_CONFIDENCE.values()), ids=list(NOT_A_CONFIDENCE)
    )
    def test_the_automatic_pass_applies_nothing(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
        answer: str,
        confidence: str,
    ) -> None:
        _ai(monkeypatch)
        provider.reply = f'{{"category": "{answer}", "confidence": {confidence}}}'
        tx_id = _row(client, "Example Vague")

        stats = _run(client)
        assert (stats["ai"], stats["unresolved"], stats["deferred"]) == (0, 1, 0)
        assert len(provider.prompts) == 1
        row = client.get(f"/transactions/{tx_id}").json()
        assert (row["category_path"], row["is_transfer"]) == (UNCATEGORIZED, False)
        assert _audits(migrated_engine, "transaction.categorize") == []
        (ask,) = _asks(migrated_engine)
        assert (ask["outcome"], ask["suggested_path"], ask["confidence"]) == (
            "no_answer",
            None,
            None,
        )
        status = client.get("/categorize/status").json()
        assert (status["waiting"], status["unplaced"]) == (0, 1)

    @pytest.mark.parametrize("answer", list(ANSWERS.values()), ids=list(ANSWERS))
    @pytest.mark.parametrize(
        "confidence", list(NOT_A_CONFIDENCE.values()), ids=list(NOT_A_CONFIDENCE)
    )
    def test_asking_on_request_applies_nothing(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
        answer: str,
        confidence: str,
    ) -> None:
        _ai(monkeypatch)
        provider.reply = f'{{"category": "{answer}", "confidence": {confidence}}}'
        tx_id = _row(client, "Example Transfer", category=DINING)

        out = _ask(client, [tx_id])
        assert out["results"] == [
            {"transaction_id": tx_id, "outcome": "no_answer", "category": DINING}
        ]
        row = client.get(f"/transactions/{tx_id}").json()
        assert (row["category_path"], row["is_transfer"]) == (DINING, False)
        assert _audits(migrated_engine, "transaction.categorize") == []
        (ask,) = _asks(migrated_engine)
        assert (ask["trigger"], ask["outcome"], ask["confidence"]) == (
            "request",
            "no_answer",
            None,
        )

    @pytest.mark.parametrize(
        ("confidence", "stored"),
        [("1", 1.0), ('"0.9"', 0.9)],
        ids=["exactly_1", "quoted_number"],
    )
    def test_a_number_from_0_to_1_is_applied(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
        confidence: str,
        stored: float,
    ) -> None:
        """The bound is inclusive (1, an integer in JSON, is a confidence), and
        a quoted number counts: small local models often quote theirs."""
        _ai(monkeypatch)
        provider.reply = f'{{"category": "[{SAVINGS}]", "confidence": {confidence}}}'
        tx_id = _row(client, "Example Transfer")
        assert _run(client)["ai"] == 1
        assert client.get(f"/transactions/{tx_id}").json()["is_transfer"] is True
        (ask,) = _asks(migrated_engine)
        assert (ask["outcome"], ask["confidence"]) == ("applied", stored)


class TestSkippedRows:
    """Rows the model cannot be asked to categorize are never sent: each
    answers ``skipped`` with the reason."""

    def _skipped(self, client: TestClient, provider: Provider, tx_id: str) -> str:
        sent = len(provider.prompts)
        (result,) = _ask(client, [tx_id])["results"]
        assert result["outcome"] == "skipped", result
        assert len(provider.prompts) == sent
        reason: str = result["reason"]
        return reason

    def test_an_unknown_id(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        assert "no transaction" in self._skipped(client, provider, str(uuid.uuid4()))

    def test_a_split(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        tx_id = _row(client, "Example Warehouse", amount="-60.00", status="posted")
        resp = client.put(
            f"/transactions/{tx_id}/split",
            json={
                "lines": [
                    {"category": GROCERIES, "amount": "-40.00"},
                    {"category": DINING, "amount": "-20.00"},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        assert "split" in self._skipped(client, provider, resp.json()["transaction_id"])

    def test_a_transfer(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        tx_id = _row(client, "Example Transfer")
        moved = client.patch(f"/transactions/{tx_id}", json={"category": f"[{SAVINGS}]"})
        assert moved.status_code == 200, moved.text
        assert moved.json()["is_transfer"] is True
        assert "transfer" in self._skipped(client, provider, moved.json()["id"])

    def test_a_securities_trade(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        resp = client.post(
            "/accounts", json={"name": "Broker", "type": "brokerage", "path": "assets.broker"}
        )
        assert resp.status_code == 201, resp.text
        tx_id = _row(client, "Example Buy", account="assets.broker", amount="-250.00")
        marked = client.patch(f"/transactions/{tx_id}", json={"securities_trade": True})
        assert marked.status_code == 200, marked.text
        assert "securities trade" in self._skipped(client, provider, tx_id)

    def test_a_balance_adjustment(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        db_session: Session,
    ) -> None:
        _ai(monkeypatch)
        account, connection = _feed_broker(db_session)
        _deposit(db_session, account, "1500.00", today() - timedelta(days=3))
        raw = _fetch(db_session, connection)
        _snapshot(db_session, account, raw, [("S0", "1000.00")])
        sf = _sf("1500.00", on=raw.fetched_at.date(), holdings=[("S0", "1000.00")])
        adjusted = trueup.true_up(
            db_session, account=account, sf_account=sf, raw_fetch=raw, stale_days=4
        )
        db_session.commit()
        assert adjusted.status == trueup.ADJUSTED
        reason = self._skipped(client, provider, str(adjusted.transaction_id))
        assert "balance adjustment" in reason

    def test_a_starting_balance(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        db_session: Session,
    ) -> None:
        _ai(monkeypatch)
        opening = ledger.opening_balances_account(db_session)
        tx = ledger.create_flat_transaction(
            db_session,
            account_ref=CHECKING,
            category_ref=str(opening.id),
            amount=Decimal("900.00"),
            date=today() - timedelta(days=90),
            requested_status=core.Status.POSTED,
            origin=core.Origin.SYSTEM,
            token=None,
            system_leg=True,
        )
        db_session.commit()
        assert "starting balance" in self._skipped(client, provider, str(tx.id))

    def test_a_row_on_a_closed_account(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        tx_id = _row(client, "Example Market", category=DINING, status="posted")
        resp = client.post(
            f"/accounts/{book[CHECKING]}/close",
            json={"adjustment_category": "expenses.adjustments"},
        )
        assert resp.status_code == 200, resp.text
        assert "closed" in self._skipped(client, provider, tx_id)

    def test_a_row_that_is_not_live(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        tx_id = _row(client, "Example Market")
        assert client.post(f"/transactions/{tx_id}/void").status_code == 200
        assert "void" in self._skipped(client, provider, tx_id)

    def test_a_row_a_correction_replaced(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch)
        tx_id = _row(client, "Example Market", category=DINING, status="posted")
        corrected = client.patch(
            f"/transactions/{tx_id}", json={"category": GROCERIES, "account": CHECKING}
        )
        assert corrected.status_code == 200, corrected.text
        assert corrected.json()["id"] != tx_id
        assert "replaced" in self._skipped(client, provider, tx_id)


# --------------------------------------------------------------------------
# Asks by an API token count toward the daily limit (#876)
# --------------------------------------------------------------------------


def _token(client: TestClient, name: str = "agent") -> dict[str, str]:
    """A read+write API token's Authorization header."""
    resp = client.post("/tokens", json={"name": name, "scopes": ["read", "write"]})
    assert resp.status_code in (200, 201), resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


def _token_ask(
    client: TestClient, auth: dict[str, str], ids: list[str], **body: Any
) -> httpx.Response:
    return client.post("/categorize/ask", json={"transaction_ids": ids, **body}, headers=auth)


def _counted_asks(engine: Engine) -> list[tuple[str, str, bool, bool]]:
    """(transaction, trigger, counted, dry_run) of every ask, oldest first."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT transaction_id::text, trigger, counted, dry_run FROM ai_category_asks"
                " ORDER BY asked_at, id"
            )
        ).all()
    return [(row[0], row[1], row[2], row[3]) for row in rows]


class TestAskByToken:
    def test_a_token_is_cut_short_then_refused_at_the_limit_and_a_person_is_not(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch, limit=2)
        auth = _token(client)
        ids = [_row(client, f"Example Shop {n}") for n in range(4)]

        resp = _token_ask(client, auth, ids[:3])
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert out["asked"] == 2 and len(provider.prompts) == 2
        assert [r["outcome"] for r in out["results"]] == ["changed", "changed", "not_asked"]
        assert "limit" in out["results"][2]["reason"]
        limit = out["limit"]
        assert (limit["daily_limit"], limit["remaining_today"], limit["left_out"]) == (2, 0, 1)
        tomorrow = (today() + timedelta(days=1)).isoformat()
        assert limit["resets_at"].startswith(tomorrow + "T00:00:00")
        assert _category(client, ids[2]) == UNCATEGORIZED

        # At the limit the next ask by a token is refused, and nothing is
        # sent: 429, retry when the day's count starts again.
        refused = _token_ask(client, auth, [ids[3]])
        assert refused.status_code == 429
        detail = refused.json()["detail"]
        assert "limit of 2" in detail and "none of these 1" in detail.lower()
        assert tomorrow in detail
        retry_after = int(refused.headers["Retry-After"])
        assert 0 < retry_after <= 24 * 60 * 60
        assert len(provider.prompts) == 2

        # The person signed in to the web app is not limited, and not counted.
        mine = _ask(client, [ids[3]])
        assert mine["counts"]["changed"] == 1 and "limit" not in mine
        status = client.get("/categorize/status").json()
        assert (status["asked_today"], status["remaining_today"]) == (2, 0)
        assert [(t, c) for _, t, c, _ in _counted_asks(migrated_engine)] == [
            ("request", True),
            ("request", True),
            ("request", False),
        ]

    def test_a_limit_of_zero_sends_nothing_for_a_token(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch, limit=0)
        auth = _token(client)
        tx_id = _row(client, "Example Shop")
        for dry_run in (False, True):
            refused = _token_ask(client, auth, [tx_id], dry_run=dry_run)
            assert refused.status_code == 422
            assert "ai_daily_limit is 0" in refused.json()["detail"]
        assert provider.prompts == []
        # The web app's ask still works.
        assert _ask(client, [tx_id])["counts"]["changed"] == 1

    def test_a_token_ask_spends_the_automatic_pass_budget(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _ai(monkeypatch, limit=3)
        auth = _token(client)
        ids = [_row(client, f"Example Shop {n}") for n in range(5)]
        assert _token_ask(client, auth, ids[:2]).status_code == 200
        stats = _run(client)
        # Two rows were categorized on request; one of the three left fits.
        assert (stats["ai"], stats["deferred"]) == (1, 2)
        assert len(provider.prompts) == 3

    def test_a_dry_run_is_counted_and_recorded(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch, limit=5)
        auth = _token(client)
        pending = _row(client, "Example Market")
        posted = _row(client, "Example Grocer", category=DINING, status="posted")
        resp = _token_ask(client, auth, [pending, posted], dry_run=True)
        assert resp.status_code == 200, resp.text
        assert (resp.json()["dry_run"], resp.json()["asked"]) == (True, 2)
        # Nothing changed.
        assert _category(client, pending) == UNCATEGORIZED
        assert _category(client, posted) == DINING
        assert _audits(migrated_engine, "transaction.categorize") == []
        # Each transaction sent is on record, marked a dry run, and counted.
        assert _counted_asks(migrated_engine) == [
            (pending, "request", True, True),
            (posted, "request", True, True),
        ]
        rows = _audits(migrated_engine, "categorize.ask")
        assert [row["entity_id"] for row in rows] == [pending, posted]
        assert all(row["after"]["dry_run"] is True for row in rows)
        assert rows[0]["after"]["outcome"] == "applied"
        status = client.get("/categorize/status").json()
        assert (status["asked_today"], status["remaining_today"]) == (2, 3)
        # A dry run's answer is not one the automatic pass remembers: the row
        # is still waiting, and the pass sends it.
        assert (status["waiting"], status["unplaced"]) == (1, 0)
        assert _run(client)["ai"] == 1
        assert _category(client, pending) == GROCERIES

    def test_a_persons_dry_run_is_recorded_and_not_counted(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch, limit=0)
        tx_id = _row(client, "Example Market")
        assert _ask(client, [tx_id], dry_run=True)["asked"] == 1
        assert _counted_asks(migrated_engine) == [(tx_id, "request", False, True)]
        (row,) = _audits(migrated_engine, "categorize.ask")
        assert (row["entity_id"], row["after"]["dry_run"]) == (tx_id, True)
        assert client.get("/categorize/status").json()["asked_today"] == 0

    def test_asks_and_the_pass_running_at_once_all_proceed(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """An ask by a token takes no lock (#876): a second ask and the
        automatic pass that start while it is sending both proceed, each
        reading the day's count before each request. The total stays within
        the limit plus what was in flight when it was reached."""
        _ai(monkeypatch, limit=3)
        auth = _token(client)
        first = [_row(client, f"Example First {n}") for n in range(2)]
        second = [_row(client, f"Example Second {n}") for n in range(2)]
        started: list[str] = []
        overlapping: list[Any] = []

        def overlap(payee: str) -> None:
            if started:
                return
            started.append(payee)
            # While "Example First 0" is on the wire, not yet counted.
            overlapping.append(_token_ask(client, auth, second))
            overlapping.append(_run(client))

        provider.during = overlap
        resp = _token_ask(client, auth, first)
        provider.during = None
        assert resp.status_code == 200, resp.text
        other, pass_stats = overlapping
        assert other.status_code == 200, other.text
        assert other.json()["asked"] == 2
        # The pass was not held back by the ask: it sent the one request the
        # day had left, and the in-flight row waits for a later day.
        assert (pass_stats["ai"], pass_stats["deferred"]) == (1, 1)
        assert provider.payees == [
            "Example First 0",
            "Example Second 0",
            "Example Second 1",
            "Example First 1",
        ]
        # The first ask's request in flight was answered and counted; after
        # it the limit stood reached, so its last row was not sent.
        out = resp.json()
        assert [r["outcome"] for r in out["results"]] == ["changed", "not_asked"]
        assert out["limit"]["left_out"] == 1
        status = client.get("/categorize/status").json()
        assert (status["asked_today"], status["remaining_today"]) == (4, 0)

    def test_parallel_token_asks_stay_within_the_limit_plus_in_flight(
        self,
        book: dict[str, str],
        client: TestClient,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        from concurrent.futures import ThreadPoolExecutor

        _ai(monkeypatch, limit=3)
        auth = _token(client)
        batches = [[_row(client, f"Example Shop {b}-{n}") for n in range(3)] for b in range(4)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            answers = list(pool.map(lambda ids: _token_ask(client, auth, ids), batches))
        # None is refused for another sender; one that starts after the limit
        # is reached is refused for the limit.
        assert {resp.status_code for resp in answers} <= {200, 429}
        # Each sender can pass the limit by at most its one request in flight.
        assert 3 <= len(provider.prompts) <= 3 + len(batches) - 1
        status = client.get("/categorize/status").json()
        assert status["asked_today"] == len(provider.prompts)
        assert sum(r.json()["asked"] for r in answers if r.status_code == 200) == len(
            provider.prompts
        )


# --------------------------------------------------------------------------
# MCP: recategorize_with_ai is the same service function
# --------------------------------------------------------------------------


class TestMcpTool:
    def test_the_tool_gives_the_same_answer_as_the_route(
        self,
        book: dict[str, str],
        admin_client: TestClient,
        live_server: LiveServer,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _ai(monkeypatch)
        tokens = {
            name: admin_client.post("/tokens", json={"name": name, "scopes": scopes}).json()[
                "token"
            ]
            for name, scopes in [("reader", ["read"]), ("agent", ["read", "write"])]
        }
        by_tool = _row(admin_client, "Example Market")
        by_route = _row(admin_client, "Example Grocer")
        unknown = str(uuid.uuid4())

        tried, applied = _mcp_call(
            live_server.url,
            tokens["agent"],
            [
                ("recategorize_with_ai", {"transaction_ids": [by_tool], "dry_run": True}),
                ("recategorize_with_ai", {"transaction_ids": [by_tool, unknown, "not-an-id"]}),
            ],
        )
        assert tried["dry_run"] is True and tried["results"][0]["outcome"] == "changed"
        assert "current_id" not in tried["results"][0]
        assert [r["outcome"] for r in applied["results"]] == ["changed", "skipped", "skipped"]
        assert applied["results"][0]["current_id"] == by_tool
        assert "not a transaction id" in applied["results"][2]["reason"]
        assert _category(admin_client, by_tool) == GROCERIES

        # The same payload and answer as the route.
        route = _ask(admin_client, [by_route])
        tool_row, route_row = applied["results"][0], route["results"][0]
        # The tool's answer also says where the day's count stands (#876).
        assert set(applied) == set(route) | {"provider_error", "limit"}
        assert {k: v for k, v in tool_row.items() if k not in ("transaction_id", "current_id")} == {
            k: v for k, v in route_row.items() if k not in ("transaction_id", "current_id")
        }
        # Every call is on record, the dry run marked; the tool's are counted.
        assert _counted_asks(migrated_engine) == [
            (by_tool, "request", True, True),
            (by_tool, "request", True, False),
            (by_route, "request", False, False),
        ]
        assert applied["limit"]["remaining_today"] == 198
        (row, _) = _audits(migrated_engine, "transaction.categorize")
        assert row["after"]["requested"] is True

        # Write scope is declared: a read token is refused, and nothing is sent.
        sent = len(provider.prompts)
        (denied,) = _mcp_call(
            live_server.url,
            tokens["reader"],
            [("recategorize_with_ai", {"transaction_ids": [by_route]})],
        )
        assert "error" in denied and "scope" in denied["error"]
        assert len(provider.prompts) == sent

    def test_the_tool_is_held_to_the_daily_limit(
        self,
        book: dict[str, str],
        admin_client: TestClient,
        live_server: LiveServer,
        provider: Provider,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Every MCP call is made with an API token, so it counts (#876)."""
        _ai(monkeypatch, limit=0)
        token = admin_client.post(
            "/tokens", json={"name": "agent", "scopes": ["read", "write"]}
        ).json()["token"]
        tx_id = _row(admin_client, "Example Market")
        (refused,) = _mcp_call(
            live_server.url,
            token,
            [("recategorize_with_ai", {"transaction_ids": [tx_id], "dry_run": True})],
        )
        assert "ai_daily_limit is 0" in refused["error"]
        assert provider.prompts == []
        # The person in the web app still can.
        assert _ask(admin_client, [tx_id])["counts"]["changed"] == 1

    def test_the_tool_refuses_without_a_provider(
        self,
        book: dict[str, str],
        admin_client: TestClient,
        live_server: LiveServer,
    ) -> None:
        token = admin_client.post(
            "/tokens", json={"name": "agent", "scopes": ["read", "write"]}
        ).json()["token"]
        tx_id = _row(admin_client, "Example Market")
        (refused,) = _mcp_call(
            live_server.url, token, [("recategorize_with_ai", {"transaction_ids": [tx_id]})]
        )
        assert "no provider is configured" in refused["error"]
