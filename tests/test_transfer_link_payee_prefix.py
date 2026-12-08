"""A transfer-link rule scoped to the part of a payee that stays the same
(issue #1191, DESIGN decision 236).

Banks put a number that changes with every payment into the payee text
(``ALEX EXAMPLE IAT **********0817``, then ``…3000``), so each spelling is its
own payee and a rule scoped to one of them could never fire twice. A confirm
whose payee holds such a number now drafts a rule scoped to the payee's
**stem** — the words before the first word with a digit — as a prefix on
each leg's own payee name, instead of to one payee and its aliases:

- the stem itself (``core.rules.payee_stem``);
- the rule shape: ``match_field='payee'``, ``match_mode='prefix'`` on a
  transfer_link rule, instead of (never with) ``payee_scope_id``;
- the auto-link pass honours it in the standard stage, the widened stage and
  an absorb, and a leg without a payee is never covered;
- a link drafts one prefix rule for every spelling (decision 241), and the
  preview's narrowed count is the count the rule then links.

Synthetic data only. Dates are offsets from the pinned test clock's day.
"""

from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser.core import rules as core_rules
from purser.schedules import DETECTION_LOOKBACK_DAYS
from tests.conftest import today
from tests.test_transfer_link_suggestions import (
    CHECKING,
    SAVINGS,
    _bank_row,
    _confirm,
    _merged_into,
    _sweep,
)
from tests.test_transfer_link_suggestions import seeded as seeded

STEM_OUT = "ALEX EXAMPLE IAT **********{ref}"
STEM_IN = "ALEX EXAMPLE IAT CREDIT {ref}"


def _ago(days: int) -> date:
    return today() - timedelta(days=days)


def _pair(
    engine: Engine,
    amount: str,
    days_ago: int,
    *,
    ref: str,
    gap: int = 0,
    out_text: str | None = None,
    in_text: str | None = None,
    to: str = SAVINGS,
) -> tuple[str, str]:
    """``amount`` leaves Checking ``days_ago`` days ago and lands on ``to``
    ``gap`` days later, under a spelling with a changing reference."""
    out_id = _bank_row(
        engine,
        CHECKING,
        f"-{amount}",
        _ago(days_ago),
        STEM_OUT.format(ref=ref) if out_text is None else out_text,
    )
    in_id = _bank_row(
        engine,
        to,
        amount,
        _ago(days_ago - gap),
        STEM_IN.format(ref=ref) if in_text is None else in_text,
    )
    return out_id, in_id


def _nameless(engine: Engine, amount: str, days_ago: int, *, gap: int = 0) -> tuple[str, str]:
    """A pair whose rows carry no payee at all."""
    out_id = _bank_row(engine, CHECKING, f"-{amount}", _ago(days_ago), None)
    in_id = _bank_row(engine, SAVINGS, amount, _ago(days_ago - gap), None)
    return out_id, in_id


def _prefix_rule(
    client: TestClient, seeded: dict[str, str], *, window_days: int | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": "transfer_link",
        "pair_account_a": seeded[CHECKING],
        "pair_account_b": seeded[SAVINGS],
        "match_field": "payee",
        "match_mode": "prefix",
        "match_text": "alex example iat",
    }
    if window_days is not None:
        body["window_days"] = window_days
    created = client.post("/rules", json=body)
    assert created.status_code == 201, created.text
    return dict(created.json())


def _activate(client: TestClient, rule_id: str, links: int) -> None:
    resp = client.post(f"/rules/{rule_id}/state", json={"state": "active", "confirm_links": links})
    assert resp.status_code == 200, resp.text


# --------------------------------------------------------------------------
# The stem
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payee", "stem"),
    [
        ("ALEX EXAMPLE IAT **********0817", "alex example iat"),
        ("ALEX EXAMPLE IAT **********3000", "alex example iat"),
        ("EXAMPLE SHOP XXXX1009", "example shop"),
        ("EXAMPLE SHOP 4025550100 CA", "example shop"),
        ("EXAMPLE SHOP 4025550100 C", "example shop"),
        # Nothing dropped: no stem, the payee scopes as before.
        ("Example Card Payment", None),
        # No word of three letters left.
        ("7-ELEVEN 1234", None),
        ("AB 1234", None),
        # Known and accepted (decision 236): a digit inside the name or a
        # reference before it gives a broad stem; the card shows it.
        ("EXAMPLE 24 HOUR 0817", "example"),
        ("REF 123456 ALEX EXAMPLE", "ref"),
    ],
)
def test_the_stem_is_the_words_before_the_first_word_with_a_digit(
    payee: str, stem: str | None
) -> None:
    assert core_rules.payee_stem(payee) == stem


# --------------------------------------------------------------------------
# The rule's shape
# --------------------------------------------------------------------------


class TestShape:
    def test_a_pair_rule_takes_a_payee_prefix(
        self, seeded: dict[str, str], client: TestClient
    ) -> None:
        rule = _prefix_rule(client, seeded)
        assert rule["type"] == "transfer_link"
        assert 'a leg\'s payee starts with "alex example iat"' in rule["predicate"]
        assert rule["payee_scope"] is None

    @pytest.mark.parametrize(
        ("extra", "message"),
        [
            ({"match_field": "description"}, "payee"),
            ({"match_mode": "contains"}, "prefix"),
            ({"match_mode": "equals"}, "prefix"),
        ],
    )
    def test_only_a_prefix_on_the_payee(
        self, seeded: dict[str, str], client: TestClient, extra: dict[str, str], message: str
    ) -> None:
        body = {
            "type": "transfer_link",
            "pair_account_a": seeded[CHECKING],
            "pair_account_b": seeded[SAVINGS],
            "match_field": "payee",
            "match_mode": "prefix",
            "match_text": "alex example iat",
            **extra,
        }
        refused = client.post("/rules", json=body)
        assert refused.status_code == 422, refused.text
        assert message in refused.text

    def test_the_database_allows_a_prefix_or_a_payee_scope_never_both(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        rule = _prefix_rule(client, seeded)
        payee = _bank_row(migrated_engine, CHECKING, "-1.00", _ago(1), "EXAMPLE PAYEE")
        with (
            pytest.raises(Exception, match="rules_transfer_link_scope_shape"),
            migrated_engine.begin() as conn,
        ):
            conn.execute(
                text(
                    "UPDATE rules SET payee_scope_id ="
                    " (SELECT payee_id FROM transactions WHERE id = :tx) WHERE id = :id"
                ),
                {"tx": payee, "id": rule["id"]},
            )


# --------------------------------------------------------------------------
# The auto-link pass: each stage, and a leg without a payee
# --------------------------------------------------------------------------


class TestPassHonoursThePrefix:
    def test_standard_stage(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        rule = _prefix_rule(client, seeded)
        matching = _pair(migrated_engine, "120.00", 30, ref="0817")
        other = _pair(
            migrated_engine,
            "130.00",
            20,
            ref="x",
            out_text="EXAMPLE OTHER 12",
            in_text="EXAMPLE OTHER CREDIT 12",
        )
        nameless = _nameless(migrated_engine, "140.00", 10)
        _activate(client, rule["id"], 1)  # links its confirmed count at once
        assert _sweep()["transfers_auto_linked"] == 0
        assert _merged_into(migrated_engine, matching[0]) is not None
        assert _merged_into(migrated_engine, other[0]) is None
        assert _merged_into(migrated_engine, nameless[0]) is None

    def test_widened_stage(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        rule = _prefix_rule(client, seeded, window_days=10)
        # Eight days apart: past the household's window, inside the rule's.
        matching = _pair(migrated_engine, "120.00", 40, ref="0817", gap=8)
        nameless = _nameless(migrated_engine, "140.00", 20, gap=8)
        _activate(client, rule["id"], 1)  # links its confirmed count at once
        assert _sweep()["transfers_auto_linked"] == 0
        assert _merged_into(migrated_engine, matching[0]) is not None
        assert _merged_into(migrated_engine, nameless[0]) is None

    def test_an_absorb_into_a_waiting_side(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        """Eight days apart, past the household's window: only the rule can
        vouch for the absorb, and only through a leg's payee."""
        rule = _prefix_rule(client, seeded, window_days=10)

        def typed(amount: str, days_ago: int, payee: str | None) -> None:
            body: dict[str, Any] = {
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": amount,
                "date": _ago(days_ago).isoformat(),
                "status": "pending",
            }
            if payee is not None:
                body["payee"] = payee
            resp = client.post("/transactions/transfer", json=body)
            assert resp.status_code == 201, resp.text

        typed("75.00", 40, "ALEX EXAMPLE IAT 9999")
        covered = _bank_row(migrated_engine, SAVINGS, "75.00", _ago(32), "SAVINGS CREDIT")
        typed("85.00", 30, None)
        uncovered = _bank_row(migrated_engine, SAVINGS, "85.00", _ago(22), None)
        _activate(client, rule["id"], 1)  # links its confirmed count at once
        assert _sweep()["transfers_absorbed"] == 0
        assert _merged_into(migrated_engine, covered) is not None
        assert _merged_into(migrated_engine, uncovered) is None


# --------------------------------------------------------------------------
# The rule a link drafts (decision 241)
# --------------------------------------------------------------------------


def _preview(client: TestClient, out_id: str, in_id: str) -> dict[str, Any]:
    resp = client.post("/matching/link-preview", json={"transaction_ids": [out_id, in_id]})
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


class TestStemDraft:
    def test_every_spelling_drafts_one_prefix_rule(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        first = _confirm(client, *_pair(migrated_engine, "250.00", 60, ref="0817"))
        assert first["repeats"] is False  # seen once
        ids = _pair(migrated_engine, "260.00", 30, ref="3000")
        preview = _preview(client, *ids)
        assert preview["repeats"] is True
        assert preview["reason"]["linked_before"] == 1
        fields = preview["rule"]["fields"]
        assert fields["match_text"] == "alex example iat"
        assert fields["payee_scope_id"] is None
        assert 'starts with "alex example iat"' in preview["rule"]["sentence"]
        made = client.post(
            "/matching/confirm-transfer",
            json={"outgoing_id": ids[0], "incoming_id": ids[1], "create_rule": True},
        )
        assert made.status_code == 200, made.text
        (rule,) = client.get("/rules", params={"type": "transfer_link"}).json()
        assert rule["payee_scope"] is None
        assert 'a leg\'s payee starts with "alex example iat"' in rule["predicate"]
        # A third spelling is covered by it: no second rule is offered.
        third = _preview(client, *_pair(migrated_engine, "270.00", 10, ref="5521"))
        assert third["covered_by"]["id"] == rule["id"]

    def test_a_payee_with_no_changing_part_scopes_as_before(
        self, seeded: dict[str, str], client: TestClient, migrated_engine: Engine
    ) -> None:
        fields = _preview(
            client,
            *_pair(
                migrated_engine,
                "250.00",
                30,
                ref="",
                out_text="Example Card Payment",
                in_text="Example Payment Received",
            ),
        )["rule"]["fields"]
        assert fields["match_text"] is None
        assert fields["payee_scope_id"] is not None

    def test_the_narrowed_count_is_the_count_the_rule_links(
        self,
        seeded: dict[str, str],
        admin_client: TestClient,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        """Variants of the stem the rule would link, a competing row on a
        third account, and an absorb: the preview's narrowed count is the
        whole-household plan's, the one the link then makes."""
        resp = admin_client.post(
            "/accounts",
            json={"name": "Example Card", "type": "credit_card", "path": "liabilities.card"},
        )
        assert resp.status_code == 201, resp.text
        old = DETECTION_LOOKBACK_DAYS + 100
        _pair(migrated_engine, "90.00", old, ref="1111")
        _pair(migrated_engine, "95.00", old + 31, ref="2222")
        # A second counterpart for the 90.00: neither links on its own.
        _bank_row(migrated_engine, "liabilities.card", "90.00", _ago(old), "EXAMPLE CARD CREDIT")
        typed = client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": "70.00",
                "date": _ago(old + 90).isoformat(),
                "payee": "ALEX EXAMPLE IAT 3333",
                "status": "pending",
            },
        )
        assert typed.status_code == 201, typed.text
        _bank_row(migrated_engine, SAVINGS, "70.00", _ago(old + 90), "SAVINGS CREDIT")
        ids = _pair(migrated_engine, "250.00", old + 62, ref="0817")
        preview = _preview(client, *ids)
        # The 95.00 pair and the absorb; not the 90.00 pair.
        assert preview["earlier"] == 2
        made = client.post(
            "/matching/confirm-transfer",
            json={
                "outgoing_id": ids[0],
                "incoming_id": ids[1],
                "create_rule": True,
                "link_earlier": True,
                "confirm_links": 2,
            },
        )
        assert made.status_code == 200, made.text
        assert made.json()["linked_by_rule"] == 2
