"""How a row got its category, in its history (#1484, decision 410): the
register's provenance tags are gone, so the history names the rule that
categorized or renamed a row, says why Purser categorized it on its own,
how sure the AI was, and who linked a transfer.

Synthetic data only.
"""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

import purser.db
from tests import test_transfers
from tests.test_rules import _card_payload, _recent
from tests.test_transfers import SETUP_TOKEN, Harness


def _changes(client: TestClient, tx_id: str) -> dict[str, str | None]:
    resp = client.get(f"/transactions/{tx_id}/history")
    assert resp.status_code == 200, resp.text
    return {c["label"]: c["detail"] for c in resp.json()["changes"]}


def _rule(client: TestClient, body: dict[str, Any]) -> str:
    resp = client.post("/rules", json=body)
    assert resp.status_code == 201, resp.text
    rule_id = str(resp.json()["id"])
    resp = client.post(f"/rules/{rule_id}/state", json={"state": "active"})
    assert resp.status_code == 200, resp.text
    return rule_id


def _category_id(client: TestClient, path: str) -> str:
    return str(next(c["id"] for c in client.get("/categories").json() if c["path"] == path))


@pytest.fixture
def feed(clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A checking account on one synthetic connection; the passes after a
    sync held back, so each test runs the one it reads."""
    from purser.feed import service

    monkeypatch.setattr(service, "after_sync", lambda window: window.close())
    harness = Harness(client, monkeypatch)
    harness.use_payload(_card_payload([], []))
    resp = client.post("/connections", json={"setup_token": SETUP_TOKEN})
    assert resp.status_code == 201, resp.text
    connection_id = resp.json()["id"]
    assert client.post(f"/connections/{connection_id}/sync").status_code == 200
    resp = client.post(
        f"/connections/{connection_id}/map",
        json={
            "external_id": "chk-1",
            "create": {"name": "Checking", "type": "checking", "path": "assets.checking"},
        },
    )
    assert resp.status_code == 200, resp.text
    resp = client.post(
        "/categories",
        json={"name": "Groceries", "type": "category_expense", "path": "expenses.groceries"},
    )
    assert resp.status_code == 201, resp.text
    return harness, connection_id


def _sync(feed: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    harness, connection_id = feed
    harness.use_payload(_card_payload(rows, []))
    harness.sync(connection_id)
    items: list[dict[str, Any]] = harness.client.get(
        "/transactions", params={"account": "assets.checking"}
    ).json()["items"]
    return items


GROCER_ROW = {
    "id": "g-1",
    "posted": 0,
    "amount": "-84.12",
    "payee": "EXMPL GROCER 10234",
    "description": "EXMPL GROCER 10234 SOMETOWN",
}


class TestRules:
    def test_a_rule_categorized_and_renamed_the_row_and_both_are_named(
        self, feed: Any, client: TestClient
    ) -> None:
        _rule(
            client,
            {
                "type": "rename",
                "match_field": "payee",
                "match_mode": "contains",
                "match_text": "EXMPL GROCER",
                "payee_name": "Example Grocer",
            },
        )
        categorize = _rule(
            client,
            {
                "type": "categorize",
                "match_field": "payee",
                "match_mode": "contains",
                "match_text": "Example Grocer",
                "category_id": _category_id(client, "expenses.groceries"),
            },
        )
        (row,) = _sync(feed, [{**GROCER_ROW, "posted": _recent(1)}])
        assert row["payee"] == "Example Grocer"
        changes = _changes(client, row["id"])
        assert changes["Category set"] == "Groceries by the rule “Example Grocer → Groceries”"
        assert changes["Payee renamed"] == (
            "from EXMPL GROCER 10234 to Example Grocer, by the rule “EXMPL GROCER → Example Grocer”"
        )
        # A rule is archived, never deleted: the row still names it.
        resp = client.post(f"/rules/{categorize}/state", json={"state": "archived"})
        assert resp.status_code == 200, resp.text
        assert _changes(client, row["id"])["Category set"] == (
            "Groceries by the rule “Example Grocer → Groceries”"
        )

    def test_withholding_descriptions_leaves_the_rule_text_out(
        self, feed: Any, client: TestClient
    ) -> None:
        _rule(
            client,
            {
                "type": "categorize",
                "match_field": "payee",
                "match_mode": "contains",
                "match_text": "EXMPL GROCER",
                "category_id": _category_id(client, "expenses.groceries"),
            },
        )
        (row,) = _sync(feed, [{**GROCER_ROW, "posted": _recent(1)}])
        resp = client.get(f"/transactions/{row['id']}/history", params={"withhold": "description"})
        assert resp.status_code == 200, resp.text
        (change,) = [c for c in resp.json()["changes"] if c["label"] == "Category set"]
        assert change["detail"] == "Groceries by a rule"


class TestAutomatic:
    def test_payee_memory_at_import_says_why(self, feed: Any, client: TestClient) -> None:
        (first,) = _sync(feed, [{**GROCER_ROW, "posted": _recent(5)}])
        resp = client.patch(f"/transactions/{first['id']}", json={"category": "expenses.groceries"})
        assert resp.status_code == 200, resp.text
        second_row = {**GROCER_ROW, "id": "g-2", "amount": "-12.40", "posted": _recent(1)}
        rows = _sync(feed, [{**GROCER_ROW, "posted": _recent(5)}, second_row])
        second = next(r for r in rows if Decimal(r["amount"]) == Decimal("-12.40"))
        assert second["category_path"] == "expenses.groceries"
        assert _changes(client, second["id"])["Category set"] == (
            "Groceries automatically, from this payee's earlier rows"
        )

    def test_the_categorize_pass_records_payee_history(self, feed: Any, client: TestClient) -> None:
        from purser import categorize
        from purser.models import AuditLog

        second_row = {**GROCER_ROW, "id": "g-2", "amount": "-12.40", "posted": _recent(1)}
        rows = _sync(feed, [{**GROCER_ROW, "posted": _recent(5)}, second_row])
        first = next(r for r in rows if Decimal(r["amount"]) == Decimal("-84.12"))
        resp = client.patch(f"/transactions/{first['id']}", json={"category": "expenses.groceries"})
        assert resp.status_code == 200, resp.text
        with purser.db.get_sessionmaker()() as session:
            stats = categorize.run(session, token=None)
            session.commit()
            assert stats["deterministic"] == 1
            entry = (
                session.query(AuditLog)
                .filter(AuditLog.action == "transaction.categorize")
                .order_by(AuditLog.at.desc())
                .first()
            )
            assert entry is not None
            assert entry.before_after["after"]["basis"] == "payee_history"

    @pytest.mark.parametrize(
        ("after", "detail"),
        [
            (
                {"source": "deterministic", "basis": "loan_payment"},
                "Groceries automatically, as a payment on a loan",
            ),
            ({"source": "deterministic"}, "Groceries automatically"),
            ({"source": "ai", "confidence": 0.82}, "Groceries by AI (82% sure)"),
            ({"source": "ai"}, "Groceries by AI"),
            ({"source": "rule", "rule_id": str(uuid.uuid4())}, "Groceries by a rule"),
        ],
    )
    def test_each_source_in_words(
        self, feed: Any, client: TestClient, after: dict[str, Any], detail: str
    ) -> None:
        from purser import audit

        (row,) = _sync(feed, [{**GROCER_ROW, "posted": _recent(1)}])
        with purser.db.get_sessionmaker()() as session:
            audit.record(
                session,
                actor_token_id=None,
                action="transaction.categorize",
                entity_type="transaction",
                entity_id=uuid.UUID(row["id"]),
                before={"category": "expenses.uncategorized"},
                after={"category": "expenses.groceries", **after},
            )
            session.commit()
        assert _changes(client, row["id"])["Category set"] == detail


class TestTransfers:
    def test_an_auto_linked_transfer_says_so_where_it_was_created(
        self, clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness = Harness(client, monkeypatch)
        harness.use_payload(test_transfers.TestAutoLinkAtImport.SIGNAL_PAYLOAD)
        harness.connect_and_map_both()
        (row,) = client.get("/transactions", params={"account": "assets.checking"}).json()["items"]
        assert row["origin"] == "system"
        body = client.get(f"/transactions/{row['id']}/history").json()
        assert body["created"]["purser"]["label"] == "Linked as a transfer automatically"


def test_a_rule_with_no_words_is_named_a_rule(feed: Any, client: TestClient) -> None:
    """A rule matching only on amount, direction or date has nothing to
    quote: "a rule → Groceries", not "every transaction → Groceries"."""
    from purser import rules

    by_amount = _rule(
        client,
        {
            "type": "categorize",
            "amount_exact": "84.12",
            "category_id": _category_id(client, "expenses.groceries"),
        },
    )
    with purser.db.get_sessionmaker()() as session:
        named = rules.rule_names(session, [uuid.UUID(by_amount)])
    assert named[uuid.UUID(by_amount)] == ("categorize", "a rule → Groceries")
