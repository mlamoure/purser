"""What a running instance does with an event outside its declaration (#979).

Tests run with strict emission (``events.STRICT``, tests/conftest.py), which
refuses such an event. A running instance must not: a missed registration,
which the static scan and strict emission are there to catch, must never
fail the sync, the import or the true-up that emits it. These tests turn
strict emission off, as in production, and make the import and the true-up
(which runs in a savepoint that never fails a sync) emit an unregistered
type and a registered type with an undeclared key:

- the write proceeds: the sync answers, the rows are imported, the true-up
  posts its adjustment;
- the events are recorded, and each problem is logged once;
- ``GET /events`` gives a token without admin scope only declared keys (an
  unregistered type's payload is left out whole) and names what it left out
  in ``undeclared``; ``withhold`` still applies to what is declared; an admin
  token gets the stored payload.

Synthetic data only.
"""

from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser import events
from tests.test_feed import FeedHarness, _serve_accounts
from tests.test_splits_feed import _connect, _row

PROBE_TYPE = "probe.unregistered"
PROBE_AMOUNT = "12.34"
PROBE_TEXT = "CANARY-UNDECLARED-TEXT"


@pytest.fixture
def harness(clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> FeedHarness:
    return FeedHarness(client, monkeypatch)


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Strict emission off, and what the log records."""
    monkeypatch.setattr(events, "STRICT", False)
    monkeypatch.setattr(events, "_LOGGED", set())
    logged: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(events.log, "error", lambda msg, **kw: logged.append((msg, kw)))
    return logged


def _probe(session: Any, where: str) -> None:
    """An unregistered type, and a registered one with an undeclared key."""
    events.emit(
        session,
        type_=PROBE_TYPE,
        payload={"where": where, "amount": PROBE_AMOUNT, "note": PROBE_TEXT},
    )
    events.emit(
        session,
        type_="transaction.posted",
        payload={"date": "2026-01-01", "description": None, "probe_amount": PROBE_AMOUNT},
    )


def _read_token(client: TestClient) -> dict[str, str]:
    resp = client.post("/tokens", json={"name": "reader", "scopes": ["read"]})
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


def _pay() -> list[dict[str, Any]]:
    return [_row("pay", 5, "2500.00", "EXAMPLE PAYROLL")]


def _what_tokens_get(client: TestClient) -> None:
    reader = _read_token(client)
    for query in ("", "&withhold=amount,description,payee"):
        body = client.get(f"/events?limit=500{query}", headers=reader)
        assert body.status_code == 200, body.text
        assert PROBE_AMOUNT not in body.text and PROBE_TEXT not in body.text, body.text
        items = body.json()
        probe = [e for e in items if e["type"] == PROBE_TYPE]
        assert probe and all(e["payload"] == {} for e in probe), probe
        assert all(e["undeclared"] == ["amount", "note", "where"] for e in probe), probe
        posted = [e for e in items if e["undeclared"] == ["probe_amount"]]
        assert posted and all("probe_amount" not in e["payload"] for e in posted)
        # Declared events are untouched.
        assert any(e["undeclared"] is None for e in items)
    full = client.get("/events?limit=500").json()  # the signed-in administrator
    stored = next(e for e in full if e["type"] == PROBE_TYPE)
    assert stored["payload"]["amount"] == PROBE_AMOUNT and stored["undeclared"] is None


class TestARunningInstance:
    def test_an_import_that_emits_an_undeclared_event_still_imports(
        self,
        harness: FeedHarness,
        production: list[tuple[str, dict[str, Any]]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from purser import split_backing

        real = split_backing.sync_cards

        def sync_cards(session: Any, **kw: Any) -> Any:
            _probe(session, "import")
            return real(session, **kw)

        monkeypatch.setattr(split_backing, "sync_cards", sync_cards)
        cid = _connect(harness, {"Demo Checking": _pay(), "Demo 401k": []})
        harness.sync(cid)
        _serve_accounts(
            harness,
            {"Demo Checking": _pay(), "Demo 401k": [_row("c", 2, "600.00", "CONTRIB")]},
        )
        result = harness.sync(cid)  # a second import emits the probes again
        assert result["imported"] == 1, result
        # Logged once per process, naming the type and the key.
        messages = [str(kw["problems"]) for _, kw in production]
        assert sum(PROBE_TYPE in m for m in messages) == 1, messages
        assert sum("probe_amount" in m for m in messages) == 1, messages
        _what_tokens_get(harness.client)

    def test_a_true_up_that_emits_an_undeclared_event_still_posts(
        self,
        harness: FeedHarness,
        production: list[tuple[str, dict[str, Any]]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Inside the true-up's savepoint: the adjustment still posts."""
        from purser.feed import trueup
        from tests import test_merges

        # A paycheck's plan entry the person keeps (the plan never sends its
        # row): the true-up is free to correct it (#1042 A3).
        pays = [_row("pay", 5, "2500.00", "EXAMPLE PAYROLL")]
        cid = test_merges._connect(harness, pays)
        client = harness.client
        (pay,) = [r for r in test_merges._live(client, "assets.checking") if r["payee"]]
        split_id = test_merges._split(client, pay["id"], "-600.00")
        resp = client.post("/merges/keep", json={"entries": [{"transaction_id": split_id}]})
        assert resp.status_code == 200, resp.text
        real = trueup.held_for_split_entries

        def held(session: Any, account: Any, as_of: Any) -> Any:
            _probe(session, "true_up")
            return real(session, account, as_of)

        monkeypatch.setattr(trueup, "held_for_split_entries", held)
        result = harness.sync(cid)
        (adjusted,) = result["balance_true_ups"]
        assert Decimal(adjusted["amount"]) == Decimal("-600.00")
        assert any(PROBE_TYPE in str(kw["problems"]) for _, kw in production)
        _what_tokens_get(client)


def test_in_strict_mode_the_same_import_fails_the_test(
    harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The suite's own mode, unchanged: the import's emit raises."""
    from purser import split_backing

    assert events.STRICT
    real = split_backing.sync_cards

    def sync_cards(session: Any, **kw: Any) -> Any:
        _probe(session, "import")
        return real(session, **kw)

    monkeypatch.setattr(split_backing, "sync_cards", sync_cards)
    cid = _connect(harness, {"Demo Checking": _pay(), "Demo 401k": []})
    with pytest.raises(events.event_registry.UnregisteredEvent):
        harness.client.post(f"/connections/{cid}/sync")
    events.VIOLATIONS.clear()  # provoked on purpose
