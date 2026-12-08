"""The transfer window is a household setting, with a recommendation band
(issue #798, DESIGN decision 195).

- ``transfer_window_days`` (0 to 7, default 5): how many days apart two bank
  rows of exactly opposite amounts on two accounts may be and still be paired
  as a transfer the way they always were: on their own when certain (a
  transfer word, a rule, a transfer schedule), otherwise a card.
- Past the setting and up to 7 days apart (or a rule's own wider window) a
  pair is only recommended: a ``transfer_pair`` card and the register's
  candidate, never linked on its own, whatever its text, in either matching
  mode.
- A person links any two rows whatever their dates: ``confirm_transfer``
  has no limit, and the register asks ``GET /matching/transfer-partners``
  for the other account's exactly opposite rows when "Transfer to X" finds
  none within the window.

Synthetic data only.
"""

from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.test_auto_match import _recommend
from tests.test_matching import _imported
from tests.test_transfer_category_agnostic import _categorize_by
from tests.test_transfer_link_window import _activate, _merged_into, _rule
from tests.test_transfer_pair_suggestions import (
    CARD,
    CHECKING,
    SAVINGS,
    _ago,
    _candidates,
    _cards,
    _decide,
    _pair,
    _pass,
    seeded,  # noqa: F401 (fixture)
)

PAID = "ONLINE PAYMENT THANK YOU"  # a transfer word: certain inside the window


def _window(client: TestClient, days: int) -> None:
    resp = client.put("/config", json={"transfer_window_days": days})
    assert resp.status_code == 200, resp.text
    assert resp.json()["values"]["transfer_window_days"] == days


def _linked(engine: Engine, *ids: str) -> bool:
    merged = {_merged_into(engine, i) for i in ids}
    return len(merged) == 1 and None not in merged


def _card_rows(client: TestClient) -> list[set[str]]:
    return [
        {c["draft"]["outgoing_id"], c["draft"]["incoming_id"]}
        for c in _cards(client, status="open")
    ]


# --------------------------------------------------------------------------
# The setting
# --------------------------------------------------------------------------


class TestTheSetting:
    def test_it_defaults_to_five_days_round_trips_and_resets(
        self, admin_client: TestClient
    ) -> None:
        assert admin_client.get("/config").json()["values"]["transfer_window_days"] == 5
        _window(admin_client, 0)
        _window(admin_client, 7)
        reset = admin_client.delete("/config/transfer_window_days")
        assert reset.status_code == 200, reset.text
        assert reset.json()["values"]["transfer_window_days"] == 5

    @pytest.mark.parametrize("bad", [-1, 8, 14, "5", 5.5, True, None])
    def test_it_takes_a_whole_number_of_days_from_0_to_7(
        self, admin_client: TestClient, bad: Any
    ) -> None:
        resp = admin_client.put("/config", json={"transfer_window_days": bad})
        assert resp.status_code == 422, resp.text
        assert admin_client.get("/config").json()["values"]["transfer_window_days"] == 5

    def test_a_change_is_audited_and_admin_only(self, admin_client: TestClient) -> None:
        _window(admin_client, 4)
        audit = admin_client.get("/audit", params={"action": "config.update"}).json()["items"]
        assert any("transfer_window_days" in str(a) for a in audit)
        resp = admin_client.post("/tokens", json={"name": "w", "scopes": ["read", "write"]})
        writer = {"Authorization": f"Bearer {resp.json()['token']}"}
        refused = admin_client.put("/config", json={"transfer_window_days": 2}, headers=writer)
        assert refused.status_code == 403


# --------------------------------------------------------------------------
# The issue's case, and the setting's window
# --------------------------------------------------------------------------


def test_the_issues_case_four_days_apart_links_on_its_own_by_default(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """#798: the card's "payment received" row four days before the bank's
    payment. Under the default window (5) the certain pair links."""
    out_id, in_id = _pair(client, migrated_engine, "120.00", 2, 6, in_text=PAID)
    assert _pass()["transfers_auto_linked"] == 1
    assert _linked(migrated_engine, out_id, in_id)


def test_a_narrower_setting_leaves_the_same_pair_to_a_card(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    _window(client, 3)
    out_id, in_id = _pair(client, migrated_engine, "120.00", 2, 6, in_text=PAID)
    stats = _pass()
    assert stats["transfers_auto_linked"] == 0
    assert _card_rows(client) == [{out_id, in_id}]


def test_window_zero_pairs_same_day_rows_only(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    _window(client, 0)
    same = _pair(client, migrated_engine, "40.00", 3, 3, in_text=PAID)
    apart = _pair(client, migrated_engine, "55.00", 3, 4, in_text=PAID)
    assert _pass()["transfers_auto_linked"] == 1
    assert _linked(migrated_engine, *same)
    assert not _linked(migrated_engine, *apart)
    assert _card_rows(client) == [set(apart)]  # one day apart is in the band


# --------------------------------------------------------------------------
# The band: recommended, never linked on its own
# --------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["when_certain", "recommend"])
def test_a_pair_six_days_apart_with_a_transfer_word_is_a_card_never_a_link(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    mode: str,
) -> None:
    if mode == "recommend":
        _recommend(client)
    out_id, in_id = _pair(
        client, migrated_engine, "300.00", 1, 7, out_text="TRANSFER TO RESERVE", in_text=PAID
    )
    assert _pass()["transfers_auto_linked"] == 0
    assert _pass()["transfers_auto_linked"] == 0  # and again: nothing in the band links
    assert not _linked(migrated_engine, out_id, in_id)
    (card,) = _cards(client, status="open")
    assert card["draft"]["date_gap_days"] == 6
    (candidate,) = _candidates(client)
    assert {candidate["outgoing_id"], candidate["incoming_id"]} == {out_id, in_id}
    assert candidate["suggestion_id"] == card["id"]

    accepted = _decide(client, card["id"], decision="accept")
    assert accepted.status_code == 200, accepted.text
    assert _linked(migrated_engine, out_id, in_id)


def test_seven_days_is_the_edge_of_the_band(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """Past 7 days Purser neither links nor recommends on its own; a person
    still links the pair."""
    seven = _pair(client, migrated_engine, "70.00", 1, 8, in_text=PAID)
    eight = _pair(client, migrated_engine, "80.00", 1, 9, in_text=PAID)
    _pass()
    assert _card_rows(client) == [set(seven)]
    assert [{c["outgoing_id"], c["incoming_id"]} for c in _candidates(client)] == [set(seven)]

    linked = client.post(
        "/matching/confirm-transfer", json={"outgoing_id": eight[0], "incoming_id": eight[1]}
    )
    assert linked.status_code == 200, linked.text
    assert _linked(migrated_engine, *eight)


def test_the_band_never_takes_a_row_the_window_pairs(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """The band pairs only what the setting's window left: a checking row
    with a savings counterpart six days away and a card counterpart two days
    away links with the card (by its word) and offers nothing."""
    out_id = _imported(
        client, migrated_engine, CHECKING, "-90.00", _ago(5), payee="EXAMPLE BANK WEB DEBIT"
    )
    far = _imported(client, migrated_engine, SAVINGS, "90.00", _ago(11), payee="DEPOSIT")
    near = _imported(client, migrated_engine, CARD, "90.00", _ago(3), payee=PAID)
    assert _pass()["transfers_auto_linked"] == 1
    assert _linked(migrated_engine, out_id, near)
    assert _merged_into(migrated_engine, far) is None
    assert _card_rows(client) == []


def test_a_hand_categorized_row_is_offered_in_the_band_not_linked(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    out_id = _imported(client, migrated_engine, CHECKING, "-64.00", _ago(1), payee="EXAMPLE STORE")
    head = _categorize_by(client, out_id, "human")
    in_id = _imported(client, migrated_engine, CARD, "64.00", _ago(7), payee=PAID)
    assert _pass()["transfers_auto_linked"] == 0
    assert _card_rows(client) == [{head, in_id}]


def test_a_rules_widened_pair_under_recommend_gets_a_card(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """A transfer_link rule widened to 10 days declares the pair; under
    Recommend nothing links, so the pair must at least be offered (it was
    neither linked nor offered before)."""
    rule_id = _rule(client, seeded, window_days=10)
    _activate(client, rule_id)
    _recommend(client)
    out_id, in_id = _pair(client, migrated_engine, "250.00", 1, 10)
    assert _pass()["transfers_auto_linked"] == 0
    assert _card_rows(client) == [{out_id, in_id}]
    (card,) = _cards(client, status="open")
    accepted = _decide(client, card["id"], decision="accept")
    assert accepted.status_code == 200, accepted.text
    assert _linked(migrated_engine, out_id, in_id)


def test_the_held_rows_card_waits_for_the_settings_window(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    from datetime import timedelta

    from purser import suggestions

    assert suggestions.held_card_wait() == timedelta(days=5)
    _window(client, 2)
    assert suggestions.held_card_wait() == timedelta(days=2)


def test_a_rule_without_its_own_window_follows_the_setting(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
) -> None:
    from purser import rules

    assert rules.effective_window_days(None) == 5
    assert rules.effective_window_days(9) == 9
    _window(client, 6)
    assert rules.effective_window_days(None) == 6


def test_reject_reaches_a_band_pair(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    out_id, in_id = _pair(client, migrated_engine, "33.00", 1, 7)
    resp = client.post(
        "/matching/transfer-candidates/reject", json={"outgoing_id": out_id, "incoming_id": in_id}
    )
    assert resp.status_code == 200, resp.text
    _pass()
    assert _card_rows(client) == []
    assert _candidates(client) == []


# --------------------------------------------------------------------------
# [account] conversion follows the window; linking by hand goes past it
# --------------------------------------------------------------------------


def test_transfer_to_x_merges_within_the_window_and_converts_past_it(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    near_out, near_in = _pair(client, migrated_engine, "21.00", 1, 5)
    far_out, far_in = _pair(client, migrated_engine, "22.00", 1, 8)
    for row in (near_out, far_out):
        resp = client.patch(f"/transactions/{row}", json={"category": f"[{CARD}]"})
        assert resp.status_code == 200, resp.text
    assert _linked(migrated_engine, near_out, near_in)
    assert _merged_into(migrated_engine, far_in) is None  # past the window: not merged


def _partners(client: TestClient, tx_id: str, account: str) -> Any:
    resp = client.get(
        "/matching/transfer-partners", params={"transaction_id": tx_id, "account": account}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_transfer_partners_lists_the_accounts_opposite_rows_nearest_first(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    out_id = _imported(client, migrated_engine, CHECKING, "-150.00", _ago(20), payee="WEB DEBIT")
    nine = _imported(client, migrated_engine, CARD, "150.00", _ago(11), payee="THANKS")
    thirty = _imported(client, migrated_engine, CARD, "150.00", _ago(50), payee="THANKS")
    _imported(client, migrated_engine, CARD, "151.00", _ago(20), payee="OTHER AMOUNT")
    _imported(client, migrated_engine, CARD, "-150.00", _ago(20), payee="SAME SIGN")
    _imported(client, migrated_engine, SAVINGS, "150.00", _ago(20), payee="OTHER ACCOUNT")

    found = _partners(client, out_id, CARD)
    assert found["window_days"] == 5
    assert [(r["id"], r["days_apart"]) for r in found["rows"]] == [(nine, 9), (thirty, 30)]
    assert found["rows"][0]["amount"] == "150.0000" or Decimal(found["rows"][0]["amount"]) == 150

    # Linking one by hand: an explicit confirm, whatever the dates.
    resp = client.post(
        "/matching/confirm-transfer", json={"outgoing_id": out_id, "incoming_id": thirty}
    )
    assert resp.status_code == 200, resp.text
    assert _linked(migrated_engine, out_id, thirty)
    # The other account's rows now: the merged one is gone.
    assert _partners(client, nine, CHECKING)["rows"] == []


def test_transfer_partners_refuses_an_unknown_row_or_account(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    out_id = _imported(client, migrated_engine, CHECKING, "-15.00", _ago(2), payee="WEB DEBIT")
    missing = client.get(
        "/matching/transfer-partners",
        params={"transaction_id": "00000000-0000-0000-0000-000000000001", "account": CARD},
    )
    assert missing.status_code == 404
    bad = client.get(
        "/matching/transfer-partners", params={"transaction_id": out_id, "account": "nope.nope"}
    )
    assert bad.status_code in (404, 422)
    same = client.get(
        "/matching/transfer-partners", params={"transaction_id": out_id, "account": CHECKING}
    )
    assert same.status_code == 422


# --------------------------------------------------------------------------
# Review of #1104: the order of the stages
# --------------------------------------------------------------------------


def test_a_pending_partner_inside_the_window_is_not_lost_to_the_band(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """The checking row's likely partner, one day later, is still pending;
    another row six days later has posted on savings. The window pairs
    first, pending included, so the register offers the 1-day pair and the
    band makes no card. (On the card itself a posted row within 7 days of
    the pending is that pending's own posted row by the reconcile step's
    rule, #407: one bank line, not two candidates.)"""
    out_id = _imported(
        client, migrated_engine, CHECKING, "-90.00", _ago(8), payee="TRANSFER TO REWARDS CARD"
    )
    _imported(client, migrated_engine, SAVINGS, "90.00", _ago(2), payee="DEPOSIT")
    pending = _imported(
        client, migrated_engine, CARD, "90.00", _ago(7), payee="PAYMENT RECEIVED", status="pending"
    )
    _pass()
    assert [(c["outgoing_id"], c["incoming_id"]) for c in _candidates(client)] == [
        (out_id, pending)
    ]
    assert _card_rows(client) == []


def test_under_recommend_a_rules_declared_pair_is_the_card(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """A 10-day rule declares checking <-> card. A savings row 6 days after
    the checking row (undeclared) and a card row 9 days after it: "when
    certain" links checking with the card, so Recommend offers that pair."""
    _activate(client, _rule(client, seeded, window_days=10))
    _recommend(client)
    out_id = _imported(client, migrated_engine, CHECKING, "-44.00", _ago(12), payee="WEB DEBIT")
    _imported(client, migrated_engine, SAVINGS, "44.00", _ago(6), payee="DEPOSIT")
    card = _imported(client, migrated_engine, CARD, "44.00", _ago(3), payee="REMITTANCE")
    _pass()
    assert _card_rows(client) == [{out_id, card}]


# --------------------------------------------------------------------------
# Paths that act on their own at 4 or 5 days under the default
# --------------------------------------------------------------------------


def _manual_transfer(client: TestClient, amount: str, on: Any) -> str:
    resp = client.post(
        "/transactions/transfer",
        json={
            "from_account": CHECKING,
            "to_account": CARD,
            "amount": amount,
            "date": on.isoformat(),
            "status": "posted",
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


@pytest.mark.parametrize(("days", "absorbed"), [(3, 0), (None, 1)])
def test_a_bank_row_is_absorbed_into_a_recorded_transfer_within_the_setting(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    days: int | None,
    absorbed: int,
) -> None:
    """A transfer a person entered, and the card's own row 4 days later
    with its transfer word: absorbed under the default window, not at 3."""
    if days is not None:
        _window(client, days)
    manual = _manual_transfer(client, "250.00", _ago(10))
    row = _imported(client, migrated_engine, CARD, "250.00", _ago(6), payee=PAID)
    assert _pass()["transfers_absorbed"] == absorbed
    assert _merged_into(migrated_engine, row) == (manual if absorbed else None)


def test_transfer_to_x_absorbs_into_a_recorded_transfer_within_the_setting(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """The conversion's absorb target: the card's row 5 days after a
    transfer a person entered, given "[checking]" by hand, joins it."""
    manual = _manual_transfer(client, "75.00", _ago(10))
    row = _imported(client, migrated_engine, CARD, "75.00", _ago(5), payee="REMITTANCE")
    resp = client.patch(f"/transactions/{row}", json={"category": f"[{CHECKING}]"})
    assert resp.status_code == 200, resp.text
    assert _merged_into(migrated_engine, row) == manual


@pytest.mark.parametrize(("rule_days", "gap", "linked"), [(4, 5, 0), (6, 6, 1), (6, 7, 0)])
def test_a_rule_widens_its_pair_only_past_the_setting(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    rule_days: int,
    gap: int,
    linked: int,
) -> None:
    """The widened stage's threshold is the setting (5): a rule of 4 days
    narrows its pair (a 5-day pair with no word is a card), a rule of 6
    links its 6-day pair, and a 7-day pair past it is only a card."""
    out_id, in_id = _pair(client, migrated_engine, "18.00", 1, 1 + gap)
    # The activation links its confirmed count at once (decision 241).
    _activate(client, _rule(client, seeded, window_days=rule_days))
    assert _pass()["transfers_auto_linked"] == 0
    assert _linked(migrated_engine, out_id, in_id) == bool(linked)
    assert _card_rows(client) == ([] if linked else [{out_id, in_id}])


def test_transfer_partners_refuses_a_split_row(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """Only a row the transfer pool holds can be linked by hand: a split is
    never a transfer (decision 118)."""
    out_id = _imported(client, migrated_engine, CHECKING, "-60.00", _ago(3), payee="WEB DEBIT")
    lines = [
        {"category": "expenses.utilities", "amount": "-30.00"},
        {"category": "expenses.utilities", "amount": "-30.00"},
    ]
    resp = client.put(f"/transactions/{out_id}/split", json={"lines": lines})
    assert resp.status_code == 200, resp.text
    split_id = resp.json()["transaction_id"]
    _imported(client, migrated_engine, CARD, "60.00", _ago(20), payee="REMITTANCE")
    refused = client.get(
        "/matching/transfer-partners", params={"transaction_id": split_id, "account": CARD}
    )
    assert refused.status_code == 422, refused.text


# --------------------------------------------------------------------------
# Two candidates (decision 205)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["when_certain", "recommend"])
@pytest.mark.parametrize("first", [CARD, SAVINGS])
def test_a_same_day_tie_links_nothing_and_offers_both(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    mode: str,
    first: str,
) -> None:
    """Two exactly opposite rows the same day, both with a transfer word:
    which was created first must not decide a link. Nothing links, in
    either mode; both pairs are cards."""
    if mode == "recommend":
        _recommend(client)
    out_id = _imported(client, migrated_engine, CHECKING, "-50.00", _ago(3), payee="TRANSFER OUT")
    second = SAVINGS if first == CARD else CARD
    a = _imported(client, migrated_engine, first, "50.00", _ago(3), payee="TRANSFER IN")
    b = _imported(client, migrated_engine, second, "50.00", _ago(3), payee="TRANSFER IN")
    assert _pass()["transfers_auto_linked"] == 0
    assert sorted(map(sorted, _card_rows(client))) == sorted(
        [sorted([out_id, a]), sorted([out_id, b])]
    )


@pytest.mark.parametrize("mode", ["when_certain", "recommend"])
def test_a_rules_pair_with_a_closer_pending_candidate_is_not_linked(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    mode: str,
) -> None:
    """A 10-day rule declares checking <-> card and its card row is 9 days
    after the checking row; a pending savings row 2 days after it is a
    second exact candidate. The rule declares the accounts, not which row:
    nothing links, and the register offers the closer pair."""
    _activate(client, _rule(client, seeded, window_days=10))
    if mode == "recommend":
        _recommend(client)
    out_id = _imported(client, migrated_engine, CHECKING, "-37.00", _ago(10), payee="WEB DEBIT")
    _imported(client, migrated_engine, CARD, "37.00", _ago(1), payee="REMITTANCE")
    pending = _imported(
        client, migrated_engine, SAVINGS, "37.00", _ago(8), payee="DEPOSIT", status="pending"
    )
    assert _pass()["transfers_auto_linked"] == 0
    assert _merged_into(migrated_engine, out_id) is None
    assert [(c["outgoing_id"], c["incoming_id"]) for c in _candidates(client)] == [
        (out_id, pending)
    ]


def test_one_candidate_still_links_and_a_second_arriving_later_changes_nothing(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """Links already made are never undone: a pair that linked as the only
    fit stays linked when a second fitting row arrives later."""
    out_id, in_id = _pair(client, migrated_engine, "61.00", 4, 3, in_text=PAID)
    assert _pass()["transfers_auto_linked"] == 1
    late = _imported(client, migrated_engine, SAVINGS, "61.00", _ago(2), payee=PAID)
    assert _pass()["transfers_auto_linked"] == 0
    assert _linked(migrated_engine, out_id, in_id)
    assert _merged_into(migrated_engine, late) is None


def test_a_machine_answer_with_two_counterparts_waits_as_cards(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """A categorize rule says the checking row is a transfer to the card,
    and the card has two exactly opposite rows inside the window: the
    rule's answer waits (no answer), both pairs are cards."""
    from tests.test_transfer_pair_suggestions import _categorize_pass, _categorize_rule

    a = _imported(client, migrated_engine, CARD, "44.00", _ago(4), payee="REMITTANCE")
    b = _imported(client, migrated_engine, CARD, "44.00", _ago(1), payee="REMITTANCE B")
    _imported(client, migrated_engine, CHECKING, "-44.00", _ago(3), payee="CARD AUTOPAY X")
    _categorize_rule(client, "card autopay x", f"[{CARD}]")
    _categorize_pass()
    assert _merged_into(migrated_engine, a) is None and _merged_into(migrated_engine, b) is None
    _pass()
    rows = _card_rows(client)
    assert len(rows) == 2 and all(any(r in pair for r in (a, b)) for pair in rows)


def test_automatic_head_agrees_with_the_automatic_pool(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    """The plan reads the automatic part of the pool in Python
    (``matching.automatic_head``): it must be the SQL clause's answer, for a
    row categorized by every kind of author."""
    import purser.db
    from purser import matching

    for i, who in enumerate(["rule", "memory", "ai", "human", "agent", None]):
        row = _imported(
            client, migrated_engine, CHECKING, f"-{10 + i}.00", _ago(2), payee="EXAMPLE STORE"
        )
        if who is not None:
            _categorize_by(client, row, who)
    with purser.db.get_sessionmaker()() as session:
        everyone, _ = matching.transfer_pool(session)
        automatic, _ = matching.transfer_pool(session, automatic=True)
        assert {r.id for r in everyone if matching.automatic_head(r)} == {r.id for r in automatic}
        assert len(everyone) == 6 and len(automatic) == 4
