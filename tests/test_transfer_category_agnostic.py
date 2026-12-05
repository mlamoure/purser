"""Transfer recommendations ignore categories (#798).

A categorize rule written for a store ("payee contains EXAMPLE STORE ->
shopping") also files the monthly payment from checking to the store's
card. Whoever gave a bank row its category (a rule, payee memory, the AI,
a person, an agent), a transfer **recommendation** treats the row as it
treats an uncategorized one: the "Possible transfers" card, the register's
candidate list, an explicit confirm. The **automatic** paths keep their
rule: a row a rule, payee memory or the AI categorized links on its own
when the pair is certain; a row a person or an agent categorized by hand
is offered as a card instead, never linked by a pass nobody confirmed.
Linking a pair makes the row a transfer, so its category goes, with the
audit row and the Undo (unlink) every link has. Rule precedence for
categories (decision 46) does not change, and a pair a person rejected
("Not a transfer") stays rejected.

The issue's own case, a pair 4 days apart, is inside the household's
transfer window (5 days by default, decision 195): it links on its own when
certain and is offered otherwise.

Synthetic data only.
"""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

import purser.db
from tests.test_matching import _imported
from tests.test_transfer_link_window import _merged_into
from tests.test_transfer_pair_suggestions import (
    CARD,
    CHECKING,
    IN_TEXT,
    _ago,
    _candidates,
    _cards,
    _categorize_pass,
    _categorize_rule,
    _head,
    _not_a_transfer,
    _pass,
    _stored_balance,
    _tx,
    seeded,  # noqa: F401 (fixture)
)

STORE_TEXT = "EXAMPLE STORE"  # the merchant's name, which the card shares
PAID_TEXT = "PAYMENT RECEIVED THANK YOU"  # the card's side: a transfer keyword

AUTOMATION = ["rule", "memory", "ai"]
BY_HAND = ["human", "agent"]
WHO = AUTOMATION + BY_HAND


def _agent(client: TestClient) -> dict[str, str]:
    resp = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


def _categorize_by(
    client: TestClient,
    row_id: str,
    who: str,
    category: str = "expenses.utilities",
    rule_text: str = STORE_TEXT,
) -> str:
    """Give the posted bank row ``row_id`` a category the way ``who`` does
    and return the row that carries the bank line now."""
    if who == "rule":
        _categorize_rule(client, rule_text.lower(), category)
        assert _categorize_pass()["rule"] == 1
    elif who in ("memory", "ai"):
        # The categorize pass books payee memory's and the AI's answers
        # through the same correction as a rule's, recording the source.
        from purser import categorize
        from purser.models import Account, Transaction

        with purser.db.get_sessionmaker()() as session:
            tx = session.get(Transaction, uuid.UUID(row_id))
            target = session.query(Account).filter(Account.path == category).one()
            assert tx is not None
            categorize._apply_category(
                session,
                tx,
                target.id,
                provenance={"source": who},
                actor_token_id=None,
                token=None,
            )
            session.commit()
    else:
        headers = _agent(client) if who == "agent" else None
        resp = client.patch(f"/transactions/{row_id}", json={"category": category}, headers=headers)
        assert resp.status_code == 200, resp.text
    head = _head(row_id)
    assert head != row_id  # a posted row is corrected: the replacement carries the line
    row = _tx(client, head)
    assert row["category_path"] == category
    assert row["origin"] == {"human": "human", "agent": "agent"}.get(who, "rule")
    return head


def _auto_links(client: TestClient) -> list[str]:
    items = client.get("/audit", params={"action": "transfer.auto_link"}).json()["items"]
    return [a["entity_id"] for a in items]


@pytest.mark.parametrize("who", AUTOMATION)
def test_an_automatically_categorized_payment_with_a_signal_links_on_its_own(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    who: str,
) -> None:
    """As on ``main``: the checking side carries the store's name a rule (or
    payee memory, or the AI) filed under a category; the card side says
    "PAYMENT". The certain pair links on its own and the category goes.
    Unlink gives both rows back as they were, and the next pass leaves them."""
    out_id = _imported(client, migrated_engine, CHECKING, "-120.00", _ago(3), payee=STORE_TEXT)
    out_head = _categorize_by(client, out_id, who)
    in_id = _imported(client, migrated_engine, CARD, "120.00", _ago(2), payee=PAID_TEXT)

    stats = _pass()

    assert stats["transfers_auto_linked"] == 1
    merged = _merged_into(migrated_engine, out_head)
    assert merged is not None and _merged_into(migrated_engine, in_id) == merged
    transfer = _tx(client, merged)
    assert transfer["is_transfer"] is True
    assert {p["account_path"] for p in transfer["postings"]} == {CHECKING, CARD}
    # The payment counts once: no spending, both balances moved.
    assert _stored_balance(client, seeded[CHECKING]) == Decimal("-120.00")
    assert _stored_balance(client, seeded[CARD]) == Decimal("120.00")
    assert _auto_links(client) == [merged]

    undo = client.post(f"/transactions/{merged}/unlink-transfer")
    assert undo.status_code == 200, undo.text
    back = _tx(client, _head(out_id))
    assert (back["category_path"], back["origin"]) == ("expenses.utilities", "rule")
    card_side = _tx(client, _head(in_id))
    assert (card_side["status"], card_side["is_transfer"]) == ("posted", False)
    # Unlinked is remembered: the next pass links nothing and offers nothing.
    assert _pass()["transfers_auto_linked"] == 0
    assert _merged_into(migrated_engine, _head(out_id)) is None
    assert _auto_links(client) == [merged]
    assert _cards(client, "open") == []
    assert _stored_balance(client, seeded[CHECKING]) == Decimal("-120.00")


@pytest.mark.parametrize("who", BY_HAND)
def test_a_hand_categorized_payment_with_a_signal_is_recommended_not_linked(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    who: str,
) -> None:
    """A category a person or an agent chose is never discarded by a link
    nobody confirmed: the certain pair becomes a "Possible transfers" card
    (on ``main`` it was neither linked nor offered), and accepting it links
    the pair."""
    out_id = _imported(client, migrated_engine, CHECKING, "-120.00", _ago(3), payee=STORE_TEXT)
    out_head = _categorize_by(client, out_id, who)
    in_id = _imported(client, migrated_engine, CARD, "120.00", _ago(2), payee=PAID_TEXT)

    assert _pass()["transfers_auto_linked"] == 0

    assert _merged_into(migrated_engine, out_head) is None
    assert _auto_links(client) == []
    (card,) = _cards(client, "open")
    assert (card["draft"]["outgoing_id"], card["draft"]["incoming_id"]) == (out_head, in_id)
    assert [(c["outgoing_id"], c["incoming_id"]) for c in _candidates(client)] == [
        (out_head, in_id)
    ]
    # A second pass still leaves the decision to the person.
    assert _pass()["transfers_auto_linked"] == 0
    accepted = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
    assert accepted.status_code == 200, accepted.text
    merged = _merged_into(migrated_engine, out_head)
    assert merged is not None
    assert _stored_balance(client, seeded[CHECKING]) == Decimal("-120.00")
    assert _stored_balance(client, seeded[CARD]) == Decimal("120.00")

    # Unlink gives the person's row back as they filed it, and the next pass
    # does nothing: no link, no card.
    undo = client.post(f"/transactions/{merged}/unlink-transfer")
    assert undo.status_code == 200, undo.text
    back = _tx(client, _head(out_id))
    assert (back["category_path"], back["origin"]) == ("expenses.utilities", who)
    assert _pass()["transfers_auto_linked"] == 0
    assert _merged_into(migrated_engine, _head(out_id)) is None
    assert _auto_links(client) == []
    assert _cards(client, "open") == []
    assert _stored_balance(client, seeded[CHECKING]) == Decimal("-120.00")


@pytest.mark.parametrize("who", WHO)
def test_a_categorized_pair_without_a_signal_gets_its_card(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    who: str,
) -> None:
    """No signal: whoever categorized the row, the pair is a candidate and
    gets the card, as an uncategorized pair does; accepting it links it."""
    out_id = _imported(client, migrated_engine, CHECKING, "-75.00", _ago(3), payee=STORE_TEXT)
    out_head = _categorize_by(client, out_id, who)
    in_id = _imported(client, migrated_engine, CARD, "75.00", _ago(2), payee=IN_TEXT)

    assert _pass()["transfers_auto_linked"] == 0

    (card,) = _cards(client, "open")
    assert (card["draft"]["outgoing_id"], card["draft"]["incoming_id"]) == (out_head, in_id)
    assert [(c["outgoing_id"], c["incoming_id"]) for c in _candidates(client)] == [
        (out_head, in_id)
    ]
    accepted = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
    assert accepted.status_code == 200, accepted.text
    assert _merged_into(migrated_engine, out_head) is not None
    assert _stored_balance(client, seeded[CHECKING]) == Decimal("-75.00")


def test_a_rejected_pair_stays_rejected_after_a_person_categorizes(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    out_id = _imported(client, migrated_engine, CHECKING, "-60.00", _ago(3), payee=STORE_TEXT)
    in_id = _imported(client, migrated_engine, CARD, "60.00", _ago(2), payee=PAID_TEXT)
    assert _not_a_transfer(client, out_id, in_id).status_code == 200

    out_head = _categorize_by(client, out_id, "human")

    assert _pass()["transfers_auto_linked"] == 0
    assert _merged_into(migrated_engine, out_head) is None
    assert _candidates(client) == []
    assert _cards(client, "open") == []


@pytest.mark.parametrize("who", [None, "rule", "human"])
def test_a_pair_four_days_apart_is_inside_the_default_window(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    who: str | None,
) -> None:
    """The issue's own case (decision 195): the card's "payment received"
    row four days before the checking payment is inside the default 5-day
    window. With the card's transfer word it links on its own, unless a
    person categorized the checking row by hand: then it is a card."""
    in_id = _imported(client, migrated_engine, CARD, "120.00", _ago(6), payee=PAID_TEXT)
    out_id = _imported(client, migrated_engine, CHECKING, "-120.00", _ago(2), payee=STORE_TEXT)
    head = out_id if who is None else _categorize_by(client, out_id, who)

    linked = _pass()["transfers_auto_linked"]
    if who == "human":
        assert linked == 0
        (card,) = _cards(client, "open")
        assert {card["draft"]["outgoing_id"], card["draft"]["incoming_id"]} == {head, in_id}
    else:
        assert linked == 1
        assert _merged_into(migrated_engine, head) == _merged_into(migrated_engine, in_id)
        assert _cards(client, "open") == []


# ---------------------------------------------------------------------------
# Property: whoever categorized the row, the pair is recommended; a link
# (automatic or confirmed) never changes a balance; a second pass is a no-op
# ---------------------------------------------------------------------------


def _real_balances(engine: Engine) -> dict[str, Decimal]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT a.path, SUM(p.amount) FROM postings p"
                " JOIN transactions t ON t.id = p.transaction_id"
                " JOIN accounts a ON a.id = p.account_id"
                " WHERE t.status IN ('posted', 'pending') AND NOT a.is_virtual"
                " GROUP BY a.path"
            )
        ).all()
    return {path: Decimal(total) for path, total in rows}


def _ledger_rows(engine: Engine) -> tuple[Any, ...]:
    with engine.connect() as conn:
        return tuple(
            conn.execute(
                text("SELECT id, status, superseded_by FROM transactions ORDER BY id")
            ).all()
        )


@settings(
    max_examples=12,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    cents=st.integers(min_value=1, max_value=10_000_000),
    who=st.sampled_from(WHO),
    gap=st.integers(min_value=0, max_value=3),
)
def test_every_categorizer_is_recommended_and_a_link_keeps_every_balance(
    seeded: dict[str, str],  # noqa: F811
    client: TestClient,
    migrated_engine: Engine,
    cents: int,
    who: str,
    gap: int,
) -> None:
    """Whoever categorized the row, the certain pair is a transfer
    candidate. Automation's categories link on the pass, a person's or an
    agent's only when confirmed; either way every real account's balance
    stays where the two bank rows put it, and the next pass links nothing
    and writes nothing."""
    amount = (Decimal(cents) / 100).quantize(Decimal("0.01"))
    tag = uuid.uuid4().hex[:8].upper()
    store = f"{STORE_TEXT} {tag}"
    # Rows carry a bank identity, as feed rows do: a merged transfer is then
    # backed on both sides, and a later example's row of the same amount is
    # never absorbed into an earlier example's link.
    out_id = _imported(
        client,
        migrated_engine,
        CHECKING,
        f"-{amount}",
        _ago(3 + gap),
        payee=store,
        content_hash=f"out-{tag}",
    )
    out_head = _categorize_by(client, out_id, who, rule_text=store)
    in_id = _imported(
        client,
        migrated_engine,
        CARD,
        str(amount),
        _ago(3),
        payee=PAID_TEXT,
        content_hash=f"in-{tag}",
    )
    assert (out_head, in_id) in {(c["outgoing_id"], c["incoming_id"]) for c in _candidates(client)}
    before = _real_balances(migrated_engine)

    linked = _pass()["transfers_auto_linked"]

    if who in AUTOMATION:
        assert linked == 1
    else:
        assert linked == 0
        confirmed = client.post(
            "/matching/confirm-transfer", json={"outgoing_id": out_head, "incoming_id": in_id}
        )
        assert confirmed.status_code == 200, confirmed.text
    assert _merged_into(migrated_engine, out_head) is not None
    assert _real_balances(migrated_engine) == before
    rows = _ledger_rows(migrated_engine)
    assert _pass()["transfers_auto_linked"] == 0
    assert _ledger_rows(migrated_engine) == rows
    assert _real_balances(migrated_engine) == before
