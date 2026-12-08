"""Linking two rows offers "Link these automatically from now on" (issue
#1228, DESIGN decision 241).

Linking two rows and automating that link are one action: every call that
links two existing rows takes ``create_rule`` (and ``link_earlier`` with its
``confirm_links``), and a read-only preview drafts the rule, says whether the
pattern repeats (decision 234's test, the checkbox's default) and how many
earlier pairs it would link. The ``transfer_link`` suggestion card is no
longer filed.

Synthetic data only. Dates are offsets from the pinned test clock's day,
because the repeat test looks back over the schedule detector's lookback.
"""

from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

import purser.db
from tests.conftest import today
from tests.test_transfer_link_suggestions import (
    CHECKING,
    IN_TEXT,
    OUT_TEXT,
    SAVINGS,
    _bank_row,
    _count,
    _merged_into,
    _sweep,
)
from tests.test_transfer_link_suggestions import seeded as seeded

GYM = "EXAMPLE GYM"


def _ago(days: int) -> date:
    return today() - timedelta(days=days)


def _pair(
    engine: Engine,
    amount: str,
    days_ago: int,
    *,
    gap: int = 0,
    out_text: str | None = OUT_TEXT,
    in_text: str | None = IN_TEXT,
) -> tuple[str, str]:
    """``amount`` leaves Checking ``days_ago`` days ago and lands on Reserve
    ``gap`` days later. No transfer word, no account name: nothing links the
    two on its own."""
    out_id = _bank_row(engine, CHECKING, f"-{amount}", _ago(days_ago), out_text)
    in_id = _bank_row(engine, SAVINGS, amount, _ago(days_ago - gap), in_text)
    return out_id, in_id


def _preview(client: TestClient, *ids: str, **extra: Any) -> dict[str, Any]:
    resp = client.post("/matching/link-preview", json={"transaction_ids": list(ids), **extra})
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _link(client: TestClient, out_id: str, in_id: str, **flags: Any) -> Any:
    return client.post(
        "/matching/confirm-transfer",
        json={"outgoing_id": out_id, "incoming_id": in_id, **flags},
    )


def _ok(resp: Any) -> dict[str, Any]:
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _rules(client: TestClient) -> list[dict[str, Any]]:
    resp = client.get("/rules", params={"type": "transfer_link"})
    assert resp.status_code == 200, resp.text
    return list(resp.json())


class TestPreview:
    def test_the_first_link_of_a_payee_drafts_a_rule_that_does_not_repeat(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        out_id, in_id = _pair(migrated_engine, "45.00", 3, out_text=GYM, in_text=GYM)
        preview = _preview(client, out_id, in_id)
        assert preview["repeats"] is False
        assert preview["covered_by"] is None
        assert (preview["earlier"], preview["later"]) == (0, 0)
        assert preview["reason"] == {"linked_before": 0, "would_link": 0}
        rule = preview["rule"]
        assert rule["fields"]["pair_account_a"] == seeded[CHECKING]
        assert rule["fields"]["pair_account_b"] == seeded[SAVINGS]
        assert rule["fields"]["effective_from"] == _ago(3).isoformat()
        assert rule["fields"]["payee_scope_id"] is not None
        assert GYM in rule["sentence"] and "Checking" in rule["sentence"]
        assert preview["start"] == _ago(3).isoformat()

    def test_a_second_link_of_the_payee_repeats(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _ok(_link(client, *_pair(migrated_engine, "250.00", 40)))
        preview = _preview(client, *_pair(migrated_engine, "250.00", 10))
        assert preview["repeats"] is True
        assert preview["reason"] == {"linked_before": 1, "would_link": 0}

    def test_an_older_unlinked_pair_is_an_earlier_one_and_makes_it_repeat(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _pair(migrated_engine, "11.00", 60)
        preview = _preview(client, *_pair(migrated_engine, "250.00", 10))
        assert preview["repeats"] is True
        assert (preview["earlier"], preview["later"]) == (1, 0)
        assert preview["reason"] == {"linked_before": 0, "would_link": 1}

    def test_a_later_unlinked_pair_counts_in_earlier_and_in_later(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _pair(migrated_engine, "11.00", 5)
        preview = _preview(client, *_pair(migrated_engine, "250.00", 30))
        # N, the activation projection with the start unset, includes it.
        assert (preview["earlier"], preview["later"]) == (1, 1)

    def test_a_payee_with_a_changing_reference_drafts_a_prefix(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        out_id, in_id = _pair(
            migrated_engine, "80.00", 5, out_text="ALEX EXAMPLE IAT 0412", in_text="DEPOSIT"
        )
        fields = _preview(client, out_id, in_id)["rule"]["fields"]
        assert (fields["match_field"], fields["match_mode"]) == ("payee", "prefix")
        assert fields["match_text"] == "alex example iat"
        assert fields["payee_scope_id"] is None

    def test_a_pair_farther_apart_than_the_window_drafts_its_gap(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        fields = _preview(client, *_pair(migrated_engine, "75.00", 20, gap=9))["rule"]["fields"]
        assert fields["window_days"] == 9
        near = _preview(client, *_pair(migrated_engine, "76.00", 20, gap=2))["rule"]["fields"]
        assert near["window_days"] is None

    def test_no_payee_drafts_the_whole_pair_off_and_counts_only_on_request(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        _pair(migrated_engine, "11.00", 60, out_text=None, in_text=None)
        ids = _pair(migrated_engine, "250.00", 10, out_text=None, in_text=None)
        preview = _preview(client, *ids)
        assert preview["repeats"] is False
        assert preview["rule"]["fields"]["payee_scope_id"] is None
        assert preview["rule"]["fields"]["match_text"] is None
        assert preview["earlier"] is None
        counted = _preview(client, *ids, counts=True)
        assert counted["repeats"] is False
        assert counted["earlier"] == 1

    def test_an_active_transfer_schedule_on_the_pair_does_not_repeat(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        resp = client.post(
            "/schedules",
            json={
                "name": "Savings sweep",
                "account": CHECKING,
                "counterparty_account": SAVINGS,
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=1",
                "dtstart": _ago(90).isoformat(),
                "amount_type": "fixed",
                "amount": "-250.00",
            },
        )
        assert resp.status_code == 201, resp.text
        _ok(_link(client, *_pair(migrated_engine, "250.00", 40)))
        assert _preview(client, *_pair(migrated_engine, "250.00", 10))["repeats"] is False

    def test_a_split_loan_payment_drafts_nothing(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        out_id = _bank_row(migrated_engine, CHECKING, "-300.00", _ago(5), OUT_TEXT)
        in_id = _bank_row(migrated_engine, SAVINGS, "250.00", _ago(5), IN_TEXT)
        preview = _preview(client, out_id, in_id)
        assert preview["rule"] is None and preview["repeats"] is False


class TestCreateRule:
    def test_create_rule_starts_on_the_pair_and_leaves_earlier_pairs(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        old = _pair(migrated_engine, "11.00", 60)
        out_id, in_id = _pair(migrated_engine, "250.00", 10)
        result = _ok(_link(client, out_id, in_id, create_rule=True))
        assert "suggestion_id" not in result
        (rule,) = _rules(client)
        assert result["rule_id"] == rule["id"]
        assert rule["state"] == "active"
        assert rule["effective_from"] == _ago(10).isoformat()
        assert result["linked_by_rule"] == 0
        # Going forward: the older pair stays as it is, even after a pass.
        _sweep()
        assert _merged_into(migrated_engine, old[0]) is None
        # A later pair the rule covers links in the ordinary pass.
        later = _pair(migrated_engine, "260.00", 2)
        _sweep()
        assert _merged_into(migrated_engine, later[0]) is not None
        assert (
            _count(
                migrated_engine,
                "SELECT COUNT(*) FROM audit_log WHERE action = 'rule.create' AND entity_id = :id",
                id=rule["id"],
            )
            == 1
        )

    def test_link_earlier_links_the_confirmed_count_at_once(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        old = _pair(migrated_engine, "11.00", 60)
        out_id, in_id = _pair(migrated_engine, "250.00", 10)
        assert _preview(client, out_id, in_id)["earlier"] == 1
        result = _ok(
            _link(client, out_id, in_id, create_rule=True, link_earlier=True, confirm_links=1)
        )
        assert result["linked_by_rule"] == 1
        (rule,) = _rules(client)
        assert rule["effective_from"] is None
        assert rule["applied_count"] == 1
        assert _merged_into(migrated_engine, old[0]) is not None

    @pytest.mark.parametrize("confirm", [None, 5])
    def test_link_earlier_without_the_count_writes_nothing(
        self,
        seeded: dict[str, str],
        client: TestClient,
        migrated_engine: Engine,
        confirm: int | None,
    ) -> None:
        old = _pair(migrated_engine, "11.00", 60)
        out_id, in_id = _pair(migrated_engine, "250.00", 10)
        resp = _link(
            client, out_id, in_id, create_rule=True, link_earlier=True, confirm_links=confirm
        )
        assert resp.status_code == 422, resp.text
        assert "confirm_links=1" in resp.json()["detail"]
        assert _rules(client) == []
        assert _merged_into(migrated_engine, out_id) is None
        assert _merged_into(migrated_engine, old[0]) is None

    def test_a_plain_link_files_no_card_and_says_the_pattern_repeats(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        first = _ok(_link(client, *_pair(migrated_engine, "250.00", 40)))
        assert first["repeats"] is False
        second = _ok(_link(client, *_pair(migrated_engine, "260.00", 10)))
        assert second["repeats"] is True
        assert OUT_TEXT in second["rule"]
        assert "rule_id" not in second
        assert client.get("/suggestions", params={"kind": "transfer_link"}).json() == []
        assert _rules(client) == []

    @pytest.mark.parametrize("state", ["active", "disabled", "draft"])
    def test_a_rule_already_covering_the_pair_is_named_and_not_doubled(
        self,
        seeded: dict[str, str],
        client: TestClient,
        migrated_engine: Engine,
        state: str,
    ) -> None:
        _ok(_link(client, *_pair(migrated_engine, "250.00", 40), create_rule=True))
        (rule,) = _rules(client)
        if state != "active":
            moved = client.post(f"/rules/{rule['id']}/state", json={"state": state})
            assert moved.status_code == 200, moved.text
        ids = _pair(migrated_engine, "250.00", 10)
        preview = _preview(client, *ids)
        assert preview["covered_by"]["id"] == rule["id"]
        assert preview["covered_by"]["state"] == state
        assert preview["repeats"] is False
        result = _ok(_link(client, *ids, create_rule=True))
        assert "rule_id" not in result
        assert result["covered_by"]["id"] == rule["id"]
        assert len(_rules(client)) == 1

    def test_the_waiting_transfer_itself_is_never_an_earlier_link(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """Example Gym, first occurrence: a Checking row turned into a
        transfer to Reserve by hand waits for Reserve's row; linking the two
        is the first time, so the box is off."""
        row = _bank_row(migrated_engine, CHECKING, "-45.00", _ago(3), GYM)
        moved = client.patch(f"/transactions/{row}", json={"category": f"[{SAVINGS}]"})
        assert moved.status_code == 200, moved.text
        transfer_id = moved.json()["id"]
        arrived = _bank_row(migrated_engine, SAVINGS, "45.00", _ago(2), GYM)
        preview = _preview(client, transfer_id, arrived)
        assert preview["reason"]["linked_before"] == 0
        assert preview["repeats"] is False
        assert preview["rule"] is not None
        joined = _ok(_link(client, transfer_id, arrived, create_rule=True))
        assert joined["merged_transaction_id"] == transfer_id
        assert joined["rule_id"] is not None


class TestCoveringByAliasGroup:
    def test_a_prefix_draft_is_covered_by_a_rule_for_the_payees_alias_group(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        ids = _pair(migrated_engine, "80.00", 5, out_text="ALEX EXAMPLE IAT 0412", in_text="X")
        with migrated_engine.connect() as conn:
            payee_id = conn.execute(
                text("SELECT payee_id FROM transactions WHERE id = :id"), {"id": ids[0]}
            ).scalar_one()
        created = client.post(
            "/rules",
            json={
                "type": "transfer_link",
                "pair_account_a": seeded[CHECKING],
                "pair_account_b": seeded[SAVINGS],
                "payee_scope_id": str(payee_id),
            },
        )
        assert created.status_code == 201, created.text
        preview = _preview(client, *ids)
        assert preview["rule"]["fields"]["match_mode"] == "prefix"
        assert preview["covered_by"]["id"] == created.json()["id"]


class TestCardsAndOtherLinks:
    def test_accepting_a_transfer_pair_card_takes_create_rule(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import transfers

        out_id, _ = _pair(migrated_engine, "250.00", 10)
        with purser.db.get_sessionmaker()() as session:
            transfers.sync_candidate_suggestions(session)
            session.commit()
        (card,) = client.get("/suggestions", params={"kind": "transfer_pair"}).json()
        refused = client.post(
            f"/suggestions/{card['id']}/decide",
            json={"decision": "snooze", "create_rule": True},
        )
        assert refused.status_code == 422, refused.text
        resp = client.post(
            f"/suggestions/{card['id']}/decide",
            json={"decision": "accept", "create_rule": True},
        )
        assert resp.status_code == 200, resp.text
        (rule,) = _rules(client)
        assert resp.json()["transfer"]["rule_id"] == rule["id"]
        assert _merged_into(migrated_engine, out_id) is not None


class TestHandEnteredRows:
    """A hand-entered row is a transfer candidate since #1229 (decision 242);
    a rule-covered posted one links like a bank row."""

    @staticmethod
    def _hand(client: TestClient, account: str, amount: str, days_ago: int) -> str:
        resp = client.post(
            "/transactions",
            json={
                "account": account,
                "category": "expenses.utilities" if amount.startswith("-") else "income.gifts",
                "amount": amount,
                "date": _ago(days_ago).isoformat(),
                "status": "posted",
                "payee": "Cash envelope",
            },
        )
        assert resp.status_code == 201, resp.text
        return str(resp.json()["id"])

    @pytest.fixture
    def cats(self, seeded: dict[str, str], client: TestClient) -> dict[str, str]:
        for name, type_, path in (
            ("Utilities", "category_expense", "expenses.utilities"),
            ("Gifts", "category_income", "income.gifts"),
        ):
            resp = client.post("/categories", json={"name": name, "type": type_, "path": path})
            assert resp.status_code in (201, 409), resp.text
        return seeded

    def test_the_bank_rows_payee_scopes_the_rule_beside_a_hand_row(
        self, cats: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        # The hand row pays (outgoing); the bank row's payee still scopes it.
        hand = self._hand(client, CHECKING, "-40.00", 5)
        bank = _bank_row(migrated_engine, SAVINGS, "40.00", _ago(4), "EXAMPLE CLUB DUES")
        preview = _preview(client, hand, bank)
        assert "EXAMPLE CLUB DUES" in preview["rule"]["sentence"]
        assert "Cash envelope" not in preview["rule"]["sentence"]

    def test_link_earlier_links_a_rule_covered_posted_hand_row(
        self, cats: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        old_hand = self._hand(client, CHECKING, "-41.00", 40)
        _bank_row(migrated_engine, SAVINGS, "41.00", _ago(39), "EXAMPLE CLUB DUES")
        hand = self._hand(client, CHECKING, "-40.00", 5)
        bank = _bank_row(migrated_engine, SAVINGS, "40.00", _ago(4), "EXAMPLE CLUB DUES")
        preview = _preview(client, hand, bank)
        assert preview["earlier"] == 1 and preview["repeats"] is True
        result = _ok(
            _link(client, hand, bank, create_rule=True, link_earlier=True, confirm_links=1)
        )
        assert result["linked_by_rule"] == 1
        assert _merged_into(migrated_engine, old_hand) is not None
