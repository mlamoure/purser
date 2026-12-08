"""A split's account line is covered by transfer rules like a one-sided pair
(issue #1228, DESIGN decision 241).

An active transfer_link rule whose two accounts are a split's own account
and the account its ``[Account]`` line books to covers that split entry and
a bank row there, by the rule's payee test (on the split or the row), amount,
start and window. As for a transfer pair (decision 205), it settles the
entry on its own only as the only fit both ways: every exact fit inside the
rule's window is a rival, covered or not. Otherwise the certain-pair test of
decision 185 decides, as before, and what is left is a card.

Synthetic data only: a fictional employer and two accounts, dates relative
to the pinned clock.
"""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

import purser.db
from tests.conftest import today
from tests.test_transfer_link_suggestions import CHECKING, SAVINGS, _bank_row, _count
from tests.test_transfer_link_suggestions import seeded as seeded

EMPLOYER = "EXAMPLE EMPLOYER"
OTHER = "OTHER PAYER"


def _ago(days: int) -> date:
    return today() - timedelta(days=days)


@pytest.fixture
def salary(seeded: dict[str, str], client: TestClient) -> dict[str, str]:
    resp = client.post(
        "/categories", json={"name": "Salary", "type": "category_income", "path": "income.salary"}
    )
    assert resp.status_code == 201, resp.text
    return seeded


def _split(client: TestClient, engine: Engine, payee: str, days_ago: int, line: str) -> str:
    """A paycheck on Checking from ``payee``, split with ``line`` to Reserve."""
    row = _bank_row(engine, CHECKING, "1000.00", _ago(days_ago), payee)
    resp = client.put(
        f"/transactions/{row}/split",
        json={
            "lines": [
                {"category": "income.salary", "amount": str(Decimal("1000.00") + Decimal(line))},
                {"category": f"[{SAVINGS}]", "amount": f"-{line}"},
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["transaction_id"])


def _rule(client: TestClient, seeded: dict[str, str], **fields: Any) -> str:
    """An active rule Checking <-> Reserve scoped to the employer."""
    body = {
        "type": "transfer_link",
        "pair_account_a": seeded[CHECKING],
        "pair_account_b": seeded[SAVINGS],
        "match_field": "payee",
        "match_mode": "prefix",
        "match_text": "example employer",
        **fields,
    }
    created = client.post("/rules", json=body)
    assert created.status_code == 201, created.text
    rule_id = created.json()["id"]
    resp = client.post(f"/rules/{rule_id}/state", json={"state": "active"})
    if resp.status_code == 422:
        count = int(resp.json()["detail"].split("would link ")[1].split(" ")[0])
        resp = client.post(
            f"/rules/{rule_id}/state", json={"state": "active", "confirm_links": count}
        )
    assert resp.status_code == 200, resp.text
    return str(rule_id)


def _settle() -> int:
    from purser import split_backing

    with purser.db.get_sessionmaker()() as session:
        settled = split_backing.settle_arrivals(session)
        session.commit()
    return settled


def _merges(engine: Engine) -> int:
    return _count(engine, "SELECT COUNT(*) FROM merges WHERE kind = 'feed_rows'")


def _applied(client: TestClient, rule_id: str) -> int:
    (rule,) = [r for r in client.get("/rules").json() if r["id"] == rule_id]
    return int(rule["applied_count"])


class TestCoveredSplitEntries:
    def test_a_covered_only_fit_settles_where_the_certain_test_would_not(
        self, salary: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _split(client, migrated_engine, EMPLOYER, 12, "200.00")
        rule_id = _rule(client, salary)
        # One 200.00 row the day after the split, another ten days after:
        # two exact rows, so the certain-pair test leaves a card; inside the
        # rule's window (the household's 5 days) only the first fits.
        near = _bank_row(migrated_engine, SAVINGS, "200.00", _ago(11), "DEPOSIT")
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(2), "DEPOSIT")
        assert _settle() == 1
        with migrated_engine.connect() as conn:
            (row_id,) = conn.execute(
                text("SELECT row_root FROM merge_rows JOIN merges ON merges.id = merge_id")
            ).one()
        assert str(row_id) == near
        assert _applied(client, rule_id) == 1
        links = client.get(f"/rules/{rule_id}/links").json()
        assert [link["kind"] for link in links] == ["split"]

    def test_a_rival_entry_inside_the_window_leaves_a_card(
        self, salary: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """Split A (the employer) and split B (another payer) both send
        200.00 to Reserve; one 200.00 row arrives. The rule covers A, but B
        fits the row too: a card, not a settlement."""
        _split(client, migrated_engine, EMPLOYER, 10, "200.00")
        _split(client, migrated_engine, OTHER, 11, "200.00")
        rule_id = _rule(client, salary)
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(9), "DEPOSIT")
        assert _settle() == 0
        assert _merges(migrated_engine) == 0
        assert _applied(client, rule_id) == 0

    def test_a_rival_row_inside_the_window_leaves_a_card(
        self, salary: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _split(client, migrated_engine, EMPLOYER, 12, "200.00")
        _rule(client, salary)
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(11), "DEPOSIT")
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(10), "DEPOSIT")
        assert _settle() == 0

    def test_a_row_outside_the_rules_window_is_not_covered(
        self, salary: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _split(client, migrated_engine, EMPLOYER, 14, "200.00")
        rule_id = _rule(client, salary, window_days=2)
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(10), "DEPOSIT")
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(2), "DEPOSIT")
        assert _settle() == 0
        assert _applied(client, rule_id) == 0

    def test_under_recommend_a_covered_fit_is_a_card(
        self, salary: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _split(client, migrated_engine, EMPLOYER, 12, "200.00")
        _rule(client, salary)
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(11), "DEPOSIT")
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(2), "DEPOSIT")
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        assert _settle() == 0

    def test_the_rule_preview_counts_what_it_would_settle(
        self, salary: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _split(client, migrated_engine, EMPLOYER, 12, "200.00")
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(11), "DEPOSIT")
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(2), "DEPOSIT")
        preview = client.post(
            "/rules/preview",
            json={
                "pair_account_a": salary[CHECKING],
                "pair_account_b": salary[SAVINGS],
                "match_field": "payee",
                "match_mode": "prefix",
                "match_text": "example employer",
            },
        )
        assert preview.status_code == 200, preview.text
        assert (preview.json()["links"], preview.json()["split_entries"]) == (1, 1)
        # Activation confirms that count and settles it at once.
        rule_id = _rule(client, salary)
        assert _merges(migrated_engine) == 1
        assert _applied(client, rule_id) == 1


class TestSplitLinkOffersARule:
    def test_accepting_a_split_card_with_create_rule_makes_the_rule(
        self, salary: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import split_backing

        split_id = _split(client, migrated_engine, EMPLOYER, 12, "200.00")
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(11), "DEPOSIT")
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(2), "DEPOSIT")
        with purser.db.get_sessionmaker()() as session:
            split_backing.sync_cards(session)
            session.commit()
        cards = client.get("/suggestions", params={"kind": "split_backing"}).json()
        card = min(cards, key=lambda c: c["draft"]["rows"][0]["date"])
        ids = [split_id, *(r["id"] for r in card["draft"]["rows"])]
        preview = client.post("/matching/link-preview", json={"transaction_ids": ids})
        assert preview.status_code == 200, preview.text
        fields = preview.json()["rule"]["fields"]
        assert (fields["pair_account_a"], fields["pair_account_b"]) == (
            salary[CHECKING],
            salary[SAVINGS],
        )
        assert fields["payee_scope_id"] is not None  # the split's payee
        resp = client.post(
            f"/suggestions/{card['id']}/decide", json={"decision": "accept", "create_rule": True}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["split_backing"]["rule_id"] is not None
        rules = client.get("/rules", params={"type": "transfer_link"}).json()
        assert [r["state"] for r in rules] == ["active"]


class TestUnmergedSplitEntries:
    def test_an_unmerged_settlement_leaves_the_rules_links_and_the_repeat_count(
        self, salary: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _split(client, migrated_engine, EMPLOYER, 20, "200.00")
        rule_id = _rule(client, salary)
        _bank_row(migrated_engine, SAVINGS, "200.00", _ago(19), "DEPOSIT")
        assert _settle() == 1
        (link,) = client.get(f"/rules/{rule_id}/links").json()
        # A second paycheck's link counts the first settlement as a repeat.
        split_2 = _split(client, migrated_engine, EMPLOYER, 5, "200.00")
        row_2 = _bank_row(migrated_engine, SAVINGS, "200.00", _ago(4), "DEPOSIT")
        moved = client.post(f"/rules/{rule_id}/state", json={"state": "archived"})
        assert moved.status_code == 200, moved.text
        preview = client.post("/matching/link-preview", json={"transaction_ids": [split_2, row_2]})
        assert preview.json()["reason"]["linked_before"] == 1
        undone = client.delete(f"/merges/{link['merge_id']}")
        assert undone.status_code == 200, undone.text
        assert client.get(f"/rules/{rule_id}/links").json() == []
        preview = client.post("/matching/link-preview", json={"transaction_ids": [split_2, row_2]})
        assert preview.json()["reason"]["linked_before"] == 0

    def test_a_merge_of_several_entries_offers_no_rule(
        self, salary: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        a = _split(client, migrated_engine, EMPLOYER, 10, "100.00")
        b = _split(client, migrated_engine, EMPLOYER, 10, "200.00")
        row = _bank_row(migrated_engine, SAVINGS, "300.00", _ago(9), "DEPOSIT")
        preview = client.post("/matching/link-preview", json={"transaction_ids": [a, b, row]})
        assert preview.status_code == 200, preview.text
        assert preview.json()["rule"] is None

    def test_two_entries_of_one_split_merged_with_one_row_offer_no_rule(
        self, salary: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        row = _bank_row(migrated_engine, CHECKING, "1000.00", _ago(10), EMPLOYER)
        split = client.put(
            f"/transactions/{row}/split",
            json={
                "lines": [
                    {"category": "income.salary", "amount": "1300.00"},
                    {"category": f"[{SAVINGS}]", "amount": "-100.00"},
                    {"category": f"[{SAVINGS}]", "amount": "-200.00"},
                ]
            },
        )
        assert split.status_code == 200, split.text
        split_id = split.json()["transaction_id"]
        deposit = _bank_row(migrated_engine, SAVINGS, "300.00", _ago(9), "DEPOSIT")
        body = {
            "entries": [
                {"transaction_id": split_id, "line": 2},
                {"transaction_id": split_id, "line": 3},
            ],
            "row_ids": [deposit],
        }
        refused = client.post("/merges", json={**body, "create_rule": True})
        assert refused.status_code == 422, refused.text
        assert "no rule can link" in refused.json()["detail"]
        assert _merges(migrated_engine) == 0
        made = client.post("/merges", json=body)
        assert made.status_code == 200, made.text
        assert made.json()["link_rule"]["rule_id"] is None
        assert made.json()["link_rule"]["repeats"] is False
