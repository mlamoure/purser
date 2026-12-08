"""An active transfer rule is edited directly, and a confirmed count is
linked at once (issue #1228, DESIGN decision 241; replaces decision 66's
freeze).

A save that changes what an active transfer_link rule links is projected
first: when it would link nothing now it saves; when it would link N pairs
it needs ``confirm_links=N`` and then links them at once. Activation links
its confirmed count at once too. The rule's detail lists the links it made.

Synthetic data only; dates relative to the pinned clock.
"""

from datetime import date, timedelta
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.conftest import today
from tests.test_transfer_link_suggestions import (
    CHECKING,
    IN_TEXT,
    OUT_TEXT,
    SAVINGS,
    _bank_row,
    _merged_into,
    _sweep,
)
from tests.test_transfer_link_suggestions import seeded as seeded


def _ago(days: int) -> date:
    return today() - timedelta(days=days)


def _pair(engine: Engine, amount: str, days_ago: int, gap: int = 0) -> tuple[str, str]:
    out_id = _bank_row(engine, CHECKING, f"-{amount}", _ago(days_ago), OUT_TEXT)
    in_id = _bank_row(engine, SAVINGS, amount, _ago(days_ago - gap), IN_TEXT)
    return out_id, in_id


def _active_rule(client: TestClient, seeded: dict[str, str], **fields: Any) -> dict[str, Any]:
    created = client.post(
        "/rules",
        json={
            "type": "transfer_link",
            "pair_account_a": seeded[CHECKING],
            "pair_account_b": seeded[SAVINGS],
            "match_field": "payee",
            "match_mode": "prefix",
            "match_text": OUT_TEXT.lower(),
            **fields,
        },
    )
    assert created.status_code == 201, created.text
    rule_id = created.json()["id"]
    resp = client.post(f"/rules/{rule_id}/state", json={"state": "active", "confirm_links": 0})
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


class TestEditActiveRule:
    def test_an_edit_that_links_nothing_saves_directly(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        rule = _active_rule(client, seeded)
        resp = client.patch(f"/rules/{rule['id']}", json={"window_days": 9})
        assert resp.status_code == 200, resp.text
        assert resp.json()["window_days"] == 9
        assert resp.json()["state"] == "active"

    def test_an_edit_that_links_pairs_needs_the_count_and_links_them_at_once(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        rule = _active_rule(client, seeded)
        far = _pair(migrated_engine, "75.00", 30, gap=9)  # outside the household's 5 days
        _sweep()
        assert _merged_into(migrated_engine, far[0]) is None
        refused = client.patch(f"/rules/{rule['id']}", json={"window_days": 10})
        assert refused.status_code == 422, refused.text
        assert "confirm_links=1" in refused.json()["detail"]
        # Refused means unchanged.
        assert client.get("/rules").json()[0]["window_days"] == 5
        preview = client.post(
            "/rules/preview",
            json={
                "rule_id": rule["id"],
                "pair_account_a": seeded[CHECKING],
                "pair_account_b": seeded[SAVINGS],
                "match_field": "payee",
                "match_mode": "prefix",
                "match_text": OUT_TEXT.lower(),
                "window_days": 10,
            },
        )
        assert preview.json()["links"] == 1
        saved = client.patch(f"/rules/{rule['id']}", json={"window_days": 10, "confirm_links": 1})
        assert saved.status_code == 200, saved.text
        assert _merged_into(migrated_engine, far[0]) is not None
        assert saved.json()["applied_count"] == 1

    def test_activation_links_its_confirmed_count_at_once(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        old = _pair(migrated_engine, "60.00", 40)
        created = client.post(
            "/rules",
            json={
                "type": "transfer_link",
                "pair_account_a": seeded[CHECKING],
                "pair_account_b": seeded[SAVINGS],
                "match_field": "payee",
                "match_mode": "prefix",
                "match_text": OUT_TEXT.lower(),
            },
        )
        rule_id = created.json()["id"]
        resp = client.post(f"/rules/{rule_id}/state", json={"state": "active", "confirm_links": 1})
        assert resp.status_code == 200, resp.text
        assert _merged_into(migrated_engine, old[0]) is not None


class TestRuleLinks:
    def test_the_links_a_rule_made_newest_first_and_unlink_removes_one(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        rule = _active_rule(client, seeded)
        first = _pair(migrated_engine, "60.00", 40)
        _sweep()
        second = _pair(migrated_engine, "61.00", 10)
        _sweep()
        links = client.get(f"/rules/{rule['id']}/links").json()
        assert [link["transaction_id"] for link in links] == [
            _merged_into(migrated_engine, second[0]),
            _merged_into(migrated_engine, first[0]),
        ]
        assert {link["kind"] for link in links} == {"merge"}
        listed = client.get("/rules").json()[0]
        assert listed["applied_count"] == 2 and listed["last_applied_at"] is not None
        assert "Checking" in listed["sentence"]
        unlinked = client.post(f"/transactions/{links[0]['transaction_id']}/unlink-transfer")
        assert unlinked.status_code == 200, unlinked.text
        after = client.get(f"/rules/{rule['id']}/links").json()
        assert [link["transaction_id"] for link in after] == [links[1]["transaction_id"]]


class TestEditCountsWhatItAdds:
    """The coordinator's rule for an edit (decision 241): the confirm counts
    only the pairs the edited rule would link now that the rule as it was
    would not; what it would link anyway stays with the ordinary pass (cards
    under Recommend)."""

    def test_a_narrowing_edit_under_recommend_saves_directly(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        rule = _active_rule(client, seeded)
        pending = _pair(migrated_engine, "60.00", 10)
        _sweep()  # under Recommend: a card, not a link
        assert _merged_into(migrated_engine, pending[0]) is None
        resp = client.patch(f"/rules/{rule['id']}", json={"amount_exact": "60.00"})
        assert resp.status_code == 200, resp.text
        assert _merged_into(migrated_engine, pending[0]) is None

    def test_a_widening_edit_confirms_and_links_only_what_it_adds(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        rule = _active_rule(client, seeded)
        pending = _pair(migrated_engine, "60.00", 30)  # the rule covers it already
        far = _pair(migrated_engine, "75.00", 20, gap=9)  # only a wider window covers it
        refused = client.patch(f"/rules/{rule['id']}", json={"window_days": 10})
        assert refused.status_code == 422, refused.text
        assert "would link 1 more" in refused.json()["detail"]
        saved = client.patch(f"/rules/{rule['id']}", json={"window_days": 10, "confirm_links": 1})
        assert saved.status_code == 200, saved.text
        assert _merged_into(migrated_engine, far[0]) is not None
        assert _merged_into(migrated_engine, pending[0]) is None  # still a card

    def test_activation_links_its_confirmed_count_under_recommend_too(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        old = _pair(migrated_engine, "60.00", 40)
        created = client.post(
            "/rules",
            json={
                "type": "transfer_link",
                "pair_account_a": seeded[CHECKING],
                "pair_account_b": seeded[SAVINGS],
                "match_field": "payee",
                "match_mode": "prefix",
                "match_text": OUT_TEXT.lower(),
            },
        )
        resp = client.post(
            f"/rules/{created.json()['id']}/state", json={"state": "active", "confirm_links": 1}
        )
        assert resp.status_code == 200, resp.text
        assert _merged_into(migrated_engine, old[0]) is not None
