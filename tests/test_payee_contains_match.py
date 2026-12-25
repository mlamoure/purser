"""Bank text that contains the schedule's payee agrees on who (#1454,
decision 397).

Banks add words to a merchant's name ("BILL PMT", "ACH", a reference
number, a city). When the schedule's payee is a run of whole words in the
bank row's payee or description, the payee agrees for automatic matching, as
``payee_match=contains`` would, whatever the amount option. A row on the day at
the scheduled amount with other wording raises a card, which asks whether it is
the payee. Synthetic data only.
"""

from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser import crypto
from tests.conftest import today
from tests.test_matching import _imported

PAYEE = "Acme Cleaning"


@pytest.fixture
def checking(admin_client: TestClient) -> TestClient:
    for path, body in (
        ("/accounts", {"name": "Checking", "type": "checking", "path": "assets.checking"}),
        (
            "/categories",
            {"name": "Cleaning", "type": "category_expense", "path": "expenses.cleaning"},
        ),
    ):
        response = admin_client.post(path, json=body)
        assert response.status_code == 201, response.text
    return admin_client


def _schedule(
    client: TestClient, payee: str = PAYEE, amount: str = "-120.00", **fields: Any
) -> date:
    response = client.post(
        "/schedules",
        json={
            "account": "assets.checking",
            "category": "expenses.cleaning",
            "payee": payee,
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "amount_type": "fixed",
            "amount": amount,
            "autopost_policy": "wait_for_match",
            **fields,
        },
    )
    assert response.status_code == 201, response.text
    instances = client.get(f"/schedules/{response.json()['id']}").json()["instances"]
    return date.fromisoformat(instances[0]["date"])


def _bank(
    client: TestClient,
    engine: Engine,
    amount: str,
    on: date,
    payee: str,
    description: str | None = None,
) -> str:
    """An imported bank row; with ``description`` its description differs
    from its payee (a bank-pending row, written as the feed would word it)."""
    if description is None:
        return _imported(client, engine, "assets.checking", amount, on, payee=payee)
    posted = _imported(client, engine, "assets.checking", amount, on, payee=payee, status="pending")
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE transactions SET description_enc = :d WHERE id = :t"),
            {"d": crypto.encrypt(description), "t": posted},
        )
    return posted


def _matches(engine: Engine, posted_id: str) -> list[tuple[str, str | None]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT state, review_reason FROM matches WHERE posted_id = :p"),
            {"p": posted_id},
        ).all()
    return [(r[0], r[1]) for r in rows]


def _cards(client: TestClient) -> list[dict[str, Any]]:
    response = client.get("/suggestions", params={"kind": "match"})
    assert response.status_code == 200, response.text
    return list(response.json())


def _run(client: TestClient) -> None:
    assert client.post("/matching/run").status_code == 200


def test_payee_plus_suffix_and_reference_is_certain(
    checking: TestClient, migrated_engine: Engine
) -> None:
    due = _schedule(checking)
    posted = _bank(
        checking, migrated_engine, "-120.00", due, "ACME CLEANING SERVICE BILL PMT 634900F028A9"
    )
    _run(checking)

    assert _matches(migrated_engine, posted) == [("confirmed", None)]
    assert _cards(checking) == []


def test_the_description_can_carry_the_payee(checking: TestClient, migrated_engine: Engine) -> None:
    due = _schedule(checking)
    posted = _bank(
        checking,
        migrated_engine,
        "-120.00",
        due,
        payee="ONLINE PMT",
        description="ONLINE PMT ACME CLEANING 0612",
    )
    _run(checking)

    assert _matches(migrated_engine, posted) == [("confirmed", None)]


def test_other_wording_at_the_scheduled_amount_asks_whether_it_is_the_payee(
    checking: TestClient, migrated_engine: Engine
) -> None:
    due = _schedule(checking)
    posted = _bank(checking, migrated_engine, "-120.00", due, "ACME JANITORIAL SVC")
    _run(checking)

    assert _matches(migrated_engine, posted) == [("proposed", "payee")]
    (card,) = _cards(checking)
    assert card["draft"]["reason"] == "payee"
    assert card["headline"] == (
        f"Is this {PAYEE}? -120.00 on {due} against -120.00 scheduled {due} on Checking"
        " — same amount"
    )


def test_other_wording_at_another_amount_is_not_suggested(
    checking: TestClient, migrated_engine: Engine
) -> None:
    due = _schedule(checking)
    posted = _bank(checking, migrated_engine, "-125.00", due, "ACME JANITORIAL SVC")
    _run(checking)

    assert _matches(migrated_engine, posted) == []


def test_whole_words_only(checking: TestClient, migrated_engine: Engine) -> None:
    """ "Ridge" is not in "BRIDGE TOLL": no agreement, so the payee is asked."""
    due = _schedule(checking, payee="Ridge", amount="-6.00")
    posted = _bank(checking, migrated_engine, "-6.00", due, "BRIDGE TOLL 0612")
    _run(checking)

    assert _matches(migrated_engine, posted) == [("proposed", "payee")]


def test_an_explicit_rule_still_decides(checking: TestClient, migrated_engine: Engine) -> None:
    """A schedule that names the bank's text keeps its rule: containing the
    payee is not enough when the rule does not name the row, so at the right
    amount and date it is a question (decision 224)."""
    due = _schedule(checking, payee_match="equals", payee_match_texts=[{"text": "ACME CLEAN CO"}])
    posted = _bank(checking, migrated_engine, "-120.00", due, "ACME CLEANING SERVICE")
    _run(checking)

    assert _matches(migrated_engine, posted) == [("proposed", "payee")]


def test_nested_payees_are_a_question(checking: TestClient, migrated_engine: Engine) -> None:
    """ "Example Media" and "Example Media Plus" both appear in the bank's
    text: two bills agree on who, so neither settles on its own."""
    due = _schedule(checking, payee="Example Media", amount="-15.00")
    _schedule(checking, payee="Example Media Plus", amount="-15.00")
    posted = _bank(checking, migrated_engine, "-15.00", due, "EXAMPLE MEDIA PLUS MONTHLY")
    _run(checking)

    assert _matches(migrated_engine, posted) == [("proposed", "ambiguous")]


def test_a_one_word_payee_still_needs_the_amount(
    checking: TestClient, migrated_engine: Engine
) -> None:
    """ "Uber" agrees with "UBER EATS": the exact amount match still asks."""
    due = _schedule(checking, payee="Uber", amount="-24.00")
    posted = _bank(checking, migrated_engine, "-31.40", due, "UBER EATS 0612 HELP.UBER.COM")
    _run(checking)

    assert _matches(migrated_engine, posted) == [("proposed", "price_changed")]
    (card,) = _cards(checking)
    assert card["headline"].startswith("Uber: ")


def test_containing_the_payee_is_enough_under_any_amount(
    checking: TestClient, migrated_engine: Engine
) -> None:
    """The three criteria are all there is: with ``any`` every amount agrees,
    so another charge whose text has the payee's words matches on its own. A
    longer bank text or an amount range is how a person rules it out."""
    due = _schedule(
        checking,
        payee="Example Bank",
        amount="-300.00",
        amount_type="estimated",
        amount_match="any",
    )
    posted = _bank(checking, migrated_engine, "-1850.00", due, "EXAMPLE BANK MORTGAGE PMT 0612")
    _run(checking)

    assert _matches(migrated_engine, posted) == [("confirmed", None)]


def test_a_card_shows_the_bank_payee_when_the_row_has_no_description(
    checking: TestClient, migrated_engine: Engine
) -> None:
    """The card's bank text, which "Remember this bank text" reads, falls back
    to the bank row's payee name."""
    due = _schedule(checking)
    posted = _imported(
        checking,
        migrated_engine,
        "assets.checking",
        "-120.00",
        due,
        payee="ACME JANITORIAL SVC",
        status="pending",
    )
    with migrated_engine.begin() as conn:
        conn.execute(
            text("UPDATE transactions SET description_enc = NULL WHERE id = :t"), {"t": posted}
        )
    _run(checking)

    (card,) = _cards(checking)
    assert card["draft"]["posted_description"] == "ACME JANITORIAL SVC"
