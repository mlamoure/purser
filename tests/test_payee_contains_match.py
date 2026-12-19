"""Bank text that contains the schedule's payee agrees on who (#1454,
decision 397).

Banks add words to a merchant's name ("BILL PMT", "ACH", a reference
number, a city). When the schedule's payee is a run of whole words in the
bank row's payee or description, the payee agrees for automatic matching, as
``payee_match=contains`` would, unless the amount match is ``any``. A near
miss still raises a card, which asks whether it is the payee. Synthetic data
only.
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


@pytest.mark.parametrize(
    ("bank", "amount", "difference"),
    [
        ("ACME JANITORIAL SVC", "-120.00", "same amount"),
        ("ACME JANITORIAL SVC", "-125.00", "5.00 more than scheduled"),
    ],
)
def test_a_near_miss_asks_whether_it_is_the_payee(
    checking: TestClient, migrated_engine: Engine, bank: str, amount: str, difference: str
) -> None:
    due = _schedule(checking)
    posted = _bank(checking, migrated_engine, amount, due, bank)
    _run(checking)

    assert _matches(migrated_engine, posted) == [("proposed", "payee")]
    (card,) = _cards(checking)
    assert card["draft"]["reason"] == "payee"
    assert card["headline"] == (
        f"Is this {PAYEE}? {amount} on {due} against -120.00 scheduled {due} on Checking"
        f" — {difference}"
    )


def test_whole_words_only(checking: TestClient, migrated_engine: Engine) -> None:
    """ "Ridge" is not in "BRIDGE TOLL": no agreement, so the payee is asked."""
    due = _schedule(checking, payee="Ridge", amount="-6.00")
    posted = _bank(checking, migrated_engine, "-6.00", due, "BRIDGE TOLL 0612")
    _run(checking)

    assert _matches(migrated_engine, posted) == [("proposed", "payee")]


def test_an_explicit_rule_still_decides(checking: TestClient, migrated_engine: Engine) -> None:
    """A schedule that names the bank's text keeps its rule: containing the
    payee is no candidate when the rule refuses the row (decision 224)."""
    due = _schedule(checking, payee_match="equals", payee_match_text="ACME CLEAN CO")
    posted = _bank(checking, migrated_engine, "-120.00", due, "ACME CLEANING SERVICE")
    _run(checking)

    assert _matches(migrated_engine, posted) == []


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


def test_containing_the_payee_does_not_count_under_any_amount(
    checking: TestClient, migrated_engine: Engine
) -> None:
    """With amount_match=any no amount stands behind the payee, so a row
    that only contains it is weighed by similarity, as before: not settled."""
    due = _schedule(
        checking,
        payee="Example Bank",
        amount="-300.00",
        amount_type="estimated",
        amount_match="any",
    )
    posted = _bank(checking, migrated_engine, "-1850.00", due, "EXAMPLE BANK MORTGAGE PMT 0612")
    _run(checking)

    assert all(state != "confirmed" for state, _ in _matches(migrated_engine, posted))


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
