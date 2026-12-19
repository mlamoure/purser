"""A pair both of whose rows a rule, a person or an agent filed under a
category is no "Possible transfers" card (#1459, decision 401).

A card charge and a statement credit of the same round amount on another
card, a week apart, paired in the recommendation band. A rule had already
filed each row under a category, so the card was noise. One filed row stays
a recommendation (#798): a rule written for a merchant also files the
payment to that merchant's card. Payee memory and the AI only guess, so
their categories do not count, and a pair with a transfer signal (a transfer
word or the other account's name, a transfer rule, a transfer schedule)
keeps its card whoever filed it. Synthetic accounts, payees and amounts.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.test_matching import _imported
from tests.test_transfer_category_agnostic import _categorize_by
from tests.test_transfer_pair_suggestions import (
    CARD,
    CHECKING,
    _ago,
    _cards,
    _categorize_rule,
    _pass,
    seeded,  # noqa: F401 (fixture)
)

OTHER_CARD = "liabilities.other_card"
DINING = "expenses.dining"
CREDITS = "income.card_credits"
CHARGE_TEXT = "EXAMPLE COFFEE HOUSE"
CREDIT_TEXT = "DINING CREDIT"


@pytest.fixture
def cards(seeded: dict[str, str], admin_client: TestClient) -> None:  # noqa: F811
    for kind, body in (
        ("/accounts", {"name": "Travel", "type": "credit_card", "path": OTHER_CARD}),
        ("/categories", {"name": "Dining", "type": "category_expense", "path": DINING}),
        ("/categories", {"name": "Credits", "type": "category_income", "path": CREDITS}),
    ):
        resp = admin_client.post(kind, json=body)
        assert resp.status_code == 201, resp.text


def _charge_and_credit(client: TestClient, engine: Engine) -> tuple[str, str]:
    """25.00 spent on one card today, a 25.00 credit on another 7 days earlier."""
    charge = _imported(client, engine, CARD, "-25.00", _ago(0), payee=CHARGE_TEXT)
    credit = _imported(client, engine, OTHER_CARD, "25.00", _ago(7), payee=CREDIT_TEXT)
    return charge, credit


def _file_both(client: TestClient, charge: str, credit: str, who: str) -> None:
    _categorize_by(client, charge, who, DINING, rule_text=CHARGE_TEXT)
    _categorize_by(client, credit, who, CREDITS, rule_text=CREDIT_TEXT)


def test_the_uncategorized_pair_is_still_a_card(
    cards: None, client: TestClient, migrated_engine: Engine
) -> None:
    charge, credit = _charge_and_credit(client, migrated_engine)
    _pass()
    (card,) = _cards(client, "open")
    assert (card["draft"]["outgoing_id"], card["draft"]["incoming_id"]) == (charge, credit)


@pytest.mark.parametrize("who", ["rule", "human", "agent"])
def test_both_rows_filed_on_purpose_get_no_card(
    cards: None, client: TestClient, migrated_engine: Engine, who: str
) -> None:
    charge, credit = _charge_and_credit(client, migrated_engine)
    _file_both(client, charge, credit, who)
    _pass()
    assert _cards(client, "all") == []


@pytest.mark.parametrize("who", ["memory", "ai"])
def test_both_rows_filed_by_a_guess_are_still_a_card(
    cards: None, client: TestClient, migrated_engine: Engine, who: str
) -> None:
    charge, credit = _charge_and_credit(client, migrated_engine)
    _file_both(client, charge, credit, who)
    _pass()
    assert len(_cards(client, "open")) == 1


def test_one_row_filed_by_a_rule_is_still_a_card(
    cards: None, client: TestClient, migrated_engine: Engine
) -> None:
    """#798: one filed row is no evidence against a transfer."""
    charge, _credit = _charge_and_credit(client, migrated_engine)
    _categorize_by(client, charge, "rule", DINING, rule_text=CHARGE_TEXT)
    _pass()
    assert len(_cards(client, "open")) == 1


def test_in_import_order_the_card_goes_once_the_rules_file_both_rows(
    cards: None, client: TestClient, migrated_engine: Engine
) -> None:
    """A sync lands the rows and cards the pair before the rules run; the
    post-sync categorization files both rows and the same pass withdraws the
    card (``feed.service.after_sync``). The ``transfer.candidate`` event the
    first card sent stays sent."""
    from purser.feed.service import after_sync

    charge, _credit = _charge_and_credit(client, migrated_engine)
    _pass()  # the importer's auto-link pass and card sync
    assert len(_cards(client, "open")) == 1
    _categorize_rule(client, CHARGE_TEXT.lower(), DINING)
    _categorize_rule(client, CREDIT_TEXT.lower(), CREDITS)

    after_sync()

    assert _cards(client, "open") == []
    (gone,) = _cards(client, "withdrawn")
    assert gone["draft"]["outgoing_id"] == charge


@pytest.mark.parametrize(("recommend", "who"), [(True, "rule"), (True, "human"), (False, "human")])
def test_a_pair_with_a_transfer_signal_filed_on_both_sides_keeps_its_card(
    cards: None, client: TestClient, migrated_engine: Engine, recommend: bool, who: str
) -> None:
    """A card payment whose texts say so, both rows filed: under Recommend
    nothing links on its own, and a row a person filed never links on its
    own, so the card is the only way the pair is offered."""
    if recommend:
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    out_id = _imported(client, migrated_engine, CHECKING, "-250.00", _ago(2), payee="CARD AUTOPAY")
    in_id = _imported(client, migrated_engine, CARD, "250.00", _ago(1), payee="PAYMENT THANK YOU")
    _categorize_by(client, out_id, who, DINING, rule_text="CARD AUTOPAY")
    _categorize_by(client, in_id, who, CREDITS, rule_text="PAYMENT THANK YOU")

    assert _pass()["transfers_auto_linked"] == 0
    assert len(_cards(client, "open")) == 1
