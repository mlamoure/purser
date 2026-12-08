"""A rule card is filed only when the rule has something to do (issue #1190,
DESIGN decision 234); for a transfer link the same test now sets the
checkbox's default (issue #1228, decision 241).

1. a transfer link repeats when the drafted rule would link another pair
   now, or when its payee was on another transfer of the pair whose newest
   is within the schedule detector's lookback; a trade-rule card is filed
   when the drafted rule selects another live row on the account (an
   unmarked one now, a marked one within the lookback);
2. the preview says how many it would link (``earlier``), the card how many
   it would mark (``projected_matches``);
3. an active transfer schedule for the pair is coverage, like a rule;
4. a trade-rule card whose evidence is all gone is withdrawn by the nightly
   pass.

Synthetic data only. Dates are offsets from the pinned test clock's day,
because the lookback is measured from today.
"""

from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser.schedules import DETECTION_LOOKBACK_DAYS
from tests.conftest import today
from tests.test_brokerage_trades import BROKER, _mark, _post
from tests.test_brokerage_trades import broker as broker
from tests.test_transfer_link_suggestions import (
    CHECKING,
    IN_TEXT,
    OUT_TEXT,
    SAVINGS,
    _bank_row,
    _confirm,
)
from tests.test_transfer_link_suggestions import seeded as seeded


def _ago(days: int) -> date:
    return today() - timedelta(days=days)


def _pair(engine: Engine, amount: str, days_ago: int) -> tuple[str, str]:
    """``amount`` leaves Checking and lands on Reserve ``days_ago`` days ago,
    both rows carrying the same payee texts."""
    out_id = _bank_row(engine, CHECKING, f"-{amount}", _ago(days_ago), OUT_TEXT)
    in_id = _bank_row(engine, SAVINGS, amount, _ago(days_ago), IN_TEXT)
    return out_id, in_id


def _nightly() -> None:
    """The nightly detection pass, as the scheduler runs it."""
    from purser import schedules

    schedules.detect_job()


def _status(engine: Engine, suggestion_id: str) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text("SELECT status FROM suggestions WHERE id = :id"), {"id": suggestion_id}
            ).scalar_one()
        )


def _withdraw_audits(engine: Engine, suggestion_id: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT COUNT(*) FROM audit_log WHERE action = 'suggestion.withdraw'"
                    " AND entity_id = :id"
                ),
                {"id": suggestion_id},
            ).scalar_one()
        )


# --------------------------------------------------------------------------
# Transfer links: decision 234's test is the checkbox's default (decision 241)
# --------------------------------------------------------------------------


def _repeats(client: TestClient, out_id: str, in_id: str) -> dict[str, Any]:
    resp = client.post("/matching/link-preview", json={"transaction_ids": [out_id, in_id]})
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


class TestTransferLinkRepeats:
    def test_a_payee_seen_once_on_the_pair_does_not_repeat(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        assert _repeats(client, *_pair(migrated_engine, "250.00", 30))["repeats"] is False

    def test_a_repeat_that_ended_long_ago_does_not_repeat(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        old = DETECTION_LOOKBACK_DAYS + 30
        _confirm(client, *_pair(migrated_engine, "250.00", old + 31))
        result = _confirm(client, *_pair(migrated_engine, "250.00", old))
        assert result["repeats"] is False

    def test_a_rule_that_would_link_another_pair_now_repeats_with_the_count(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        # Old history the rule could still reach: two unlinked pairs from the
        # same payee, with no name signal, so nothing links them today.
        old = DETECTION_LOOKBACK_DAYS + 100
        _pair(migrated_engine, "90.00", old)
        _pair(migrated_engine, "95.00", old + 31)
        preview = _repeats(client, *_pair(migrated_engine, "250.00", old + 62))
        assert preview["repeats"] is True
        assert preview["reason"] == {"linked_before": 0, "would_link": 2}
        assert preview["earlier"] == 2

    def test_the_count_weighs_a_competing_row_elsewhere_as_the_link_does(
        self,
        seeded: dict[str, str],
        admin_client: TestClient,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        """The count is planned over the rows of the payee's amounts only,
        never the whole household; a row of the same amount on a third
        account, from another payee, still competes, exactly as in the
        whole-household plan the link then runs."""
        resp = admin_client.post(
            "/accounts",
            json={"name": "Example Card", "type": "credit_card", "path": "liabilities.card"},
        )
        assert resp.status_code == 201, resp.text
        old = DETECTION_LOOKBACK_DAYS + 100
        out_90, _ = _pair(migrated_engine, "90.00", old)
        _pair(migrated_engine, "95.00", old + 31)
        # The 90.00 leaving Checking now has two exact counterparts: Reserve's
        # and this one, so neither pair links on its own (decision 205).
        _bank_row(migrated_engine, "liabilities.card", "90.00", _ago(old), "EXAMPLE CARD CREDIT")
        # A transfer typed by hand under the payee, waiting for its bank side,
        # and that side's bank row: the rule would absorb it.
        typed = client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": "70.00",
                "date": _ago(old + 90).isoformat(),
                "payee": OUT_TEXT,
                "status": "pending",
            },
        )
        assert typed.status_code == 201, typed.text
        _bank_row(migrated_engine, CHECKING, "-70.00", _ago(old + 90), "EXAMPLE WEB DEBIT")
        # Unrelated rows of other amounts, anywhere, change nothing.
        _bank_row(migrated_engine, CHECKING, "-41.00", _ago(10), "EXAMPLE SHOP")
        _bank_row(migrated_engine, "liabilities.card", "-41.00", _ago(10), "EXAMPLE SHOP")
        ids = _pair(migrated_engine, "250.00", old + 62)
        # The 95.00 pair and the absorb; not the 90.00 pair.
        assert _repeats(client, *ids)["earlier"] == 2
        made = _confirm(client, *ids, create_rule=True, link_earlier=True, confirm_links=2)
        assert made["linked_by_rule"] == 2
        assert out_90  # stays a candidate for a person


class TestTransferScheduleCoversThePair:
    @staticmethod
    def _schedule(client: TestClient, *, reverse: bool = False) -> str:
        body: dict[str, Any] = {
            "name": "Savings sweep",
            "account": SAVINGS if reverse else CHECKING,
            "counterparty_account": CHECKING if reverse else SAVINGS,
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=1",
            "dtstart": _ago(90).isoformat(),
            "amount_type": "fixed",
            "amount": "-250.00",
        }
        resp = client.post("/schedules", json=body)
        assert resp.status_code == 201, resp.text
        return str(resp.json()["id"])

    @pytest.mark.parametrize("reverse", [False, True])
    def test_an_active_transfer_schedule_does_not_repeat(
        self,
        seeded: dict[str, str],
        client: TestClient,
        migrated_engine: Engine,
        reverse: bool,
    ) -> None:
        self._schedule(client, reverse=reverse)
        _confirm(client, *_pair(migrated_engine, "250.00", 60))
        result = _confirm(client, *_pair(migrated_engine, "250.00", 30))
        assert result["repeats"] is False

    def test_a_paused_schedule_is_not_coverage(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        schedule_id = self._schedule(client)
        paused = client.post(f"/schedules/{schedule_id}/pause")
        assert paused.status_code == 200, paused.text
        _confirm(client, *_pair(migrated_engine, "250.00", 60))
        result = _confirm(client, *_pair(migrated_engine, "250.00", 30))
        assert result["repeats"] is True


# --------------------------------------------------------------------------
# Trade-rule cards
# --------------------------------------------------------------------------


class TestTradeRuleFiledWhenWorthIt:
    def test_a_row_like_no_other_files_nothing(
        self, broker: dict[str, str], admin_client: TestClient
    ) -> None:
        row = _post(admin_client, BROKER, "-10.00", payee="YOU BOUGHT")
        marked = _mark(admin_client, row["id"])
        assert marked.status_code == 200, marked.text
        assert marked.json()["suggestion_id"] is None

    def test_an_unmarked_row_the_rule_would_mark_files_with_the_count(
        self, broker: dict[str, str], admin_client: TestClient
    ) -> None:
        old = DETECTION_LOOKBACK_DAYS + 100
        _post(admin_client, BROKER, "-15.00", payee="YOU BOUGHT", on=_ago(old))
        _post(admin_client, BROKER, "-16.00", payee="YOU BOUGHT", on=_ago(old + 1))
        sid = _mark(
            admin_client, _post(admin_client, BROKER, "-10.00", payee="YOU BOUGHT")["id"]
        ).json()["suggestion_id"]
        assert sid is not None
        card = admin_client.get(f"/suggestions/{sid}").json()
        assert card["evidence_summary"]["count"] == 1
        assert card["evidence_summary"]["projected_matches"] == 2
        accepted = admin_client.post(f"/suggestions/{sid}/decide", json={"decision": "accept"})
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["projected_matches"] == 2

    def test_the_second_recent_mark_files_the_card_with_both_as_evidence(
        self, broker: dict[str, str], admin_client: TestClient
    ) -> None:
        first = _mark(
            admin_client,
            _post(admin_client, BROKER, "-10.00", payee="YOU BOUGHT", on=_ago(40))["id"],
        ).json()
        assert first["suggestion_id"] is None
        second = _mark(
            admin_client, _post(admin_client, BROKER, "-20.00", payee="YOU BOUGHT")["id"]
        ).json()
        sid = second["suggestion_id"]
        assert sid is not None
        card = admin_client.get(f"/suggestions/{sid}").json()
        assert {o["transaction_id"] for o in card["evidence"]["occurrences"]} == {
            first["id"],
            second["id"],
        }
        assert card["evidence_summary"]["projected_matches"] == 0

    def test_a_mark_like_one_from_long_ago_files_nothing(
        self, broker: dict[str, str], admin_client: TestClient
    ) -> None:
        old = DETECTION_LOOKBACK_DAYS + 30
        _mark(
            admin_client,
            _post(admin_client, BROKER, "-10.00", payee="YOU BOUGHT", on=_ago(old))["id"],
        )
        again = _mark(
            admin_client,
            _post(admin_client, BROKER, "-20.00", payee="YOU BOUGHT", on=_ago(old - 5))["id"],
        )
        assert again.json()["suggestion_id"] is None


class TestTradeRuleEvidenceGone:
    def test_a_card_whose_rows_were_all_changed_back_is_withdrawn(
        self, broker: dict[str, str], admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        first = _mark(
            admin_client,
            _post(admin_client, BROKER, "-10.00", payee="YOU BOUGHT", on=_ago(40))["id"],
        ).json()
        second = _mark(
            admin_client, _post(admin_client, BROKER, "-20.00", payee="YOU BOUGHT")["id"]
        ).json()
        sid = second["suggestion_id"]
        for marked in (first, second):
            back = admin_client.patch(
                f"/transactions/{marked['id']}", json={"category": "expenses.fees"}
            )
            assert back.status_code == 200, back.text
        _nightly()
        assert _status(migrated_engine, sid) == "withdrawn"
        assert _withdraw_audits(migrated_engine, sid) == 1

    def test_a_card_with_one_row_still_marked_stays(
        self, broker: dict[str, str], admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        first = _mark(
            admin_client,
            _post(admin_client, BROKER, "-10.00", payee="YOU BOUGHT", on=_ago(40))["id"],
        ).json()
        sid = _mark(
            admin_client, _post(admin_client, BROKER, "-20.00", payee="YOU BOUGHT")["id"]
        ).json()["suggestion_id"]
        back = admin_client.patch(
            f"/transactions/{first['id']}", json={"category": "expenses.fees"}
        )
        assert back.status_code == 200, back.text
        _nightly()
        assert _status(migrated_engine, sid) == "open"
