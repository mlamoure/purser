"""A transfer occurrence paid at a different amount raises a Payment
variations card (#1452).

A recurring transfer schedule (a loan or card payment, a contribution) that
posts its occurrence on its date (``auto_post``, the default) holds a pending
two-leg transfer. The fed account's bank row joins it on its own only at
exactly the side's amount (or within the schedule's amount match); a row
that differs by a few cents used to land uncategorized beside the counted
transfer, with no card and the occurrence still open. Synthetic data only;
dates are anchored in June 2026 as in ``tests/test_schedule_transfer_signal``.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser import due_entries
from tests.conftest import PinnedClock
from tests.test_matching import _imported
from tests.test_schedule_transfer_signal import _june_instance, _transfer_schedule
from tests.test_transfers import SETUP_TOKEN, Harness, _epoch

CHECKING = "assets.checking"
LOAN = "liabilities.car_loan"
PAYEE = "Example Auto Finance"


def _payload(checking: list[dict[str, Any]], loan: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Checking reports its balance; the lender reports none, so its
    balance true-up (decision 390, its own tests) stays out of these."""
    accounts = [
        {
            "id": "chk",
            "name": "Example Checking",
            "currency": "USD",
            "org": {"name": "Example Financial"},
            "balance": str(sum((Decimal(r["amount"]) for r in checking), Decimal(0))),
            "transactions": checking,
        }
    ]
    if loan is not None:
        accounts.append(
            {
                "id": "loan",
                "name": "Example Auto Loan",
                "currency": "USD",
                "org": {"name": "Example Financial"},
                "transactions": loan,
            }
        )
    return {"errors": [], "accounts": accounts}


def _entered_loan_payment(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    *,
    loan_fed: bool,
    amount_match: dict[str, str] | None = None,
    auto_match: str = "when_certain",
) -> tuple[Harness, str, str]:
    """Checking with a feed, a loan with or without one, and the June
    occurrence of a 482.04 auto-posted payment entered (pending)."""
    harness = Harness(client, monkeypatch)
    response = client.put("/config", json={"auto_match": auto_match})
    assert response.status_code == 200, response.text
    harness.use_payload(_payload([], [] if loan_fed else None))
    response = client.post("/connections", json={"setup_token": SETUP_TOKEN})
    assert response.status_code == 201, response.text
    connection_id = response.json()["id"]
    harness.sync(connection_id)
    mapped = [("chk", CHECKING, "checking")] + ([("loan", LOAN, "loan")] if loan_fed else [])
    for external_id, path, kind in mapped:
        response = client.post(
            f"/connections/{connection_id}/map",
            json={
                "external_id": external_id,
                "create": {"name": external_id, "type": kind, "path": path},
            },
        )
        assert response.status_code == 200, response.text
    if not loan_fed:
        response = client.post("/accounts", json={"name": "Car Loan", "type": "loan", "path": LOAN})
        assert response.status_code == 201, response.text
    schedule_id = _transfer_schedule(
        client,
        name=None,
        payee=PAYEE,
        counterparty_account=LOAN,
        amount="-482.04",
        autopost_policy="auto_post",
        **(amount_match or {}),
    )
    expected_id = _june_instance(schedule_id)
    due_entries.run_job()
    entered = client.get(f"/transactions/{expected_id}").json()
    assert (entered["status"], entered["is_transfer"]) == ("pending", True)
    return harness, connection_id, expected_id


def _checking_row(amount: str, day: int = 20) -> dict[str, Any]:
    return {
        "id": "chk-out",
        "posted": _epoch(day),
        "amount": f"-{amount}",
        "description": "EXAMPLE AUTO FINANCE PMT",
    }


def _lender_row(amount: str, day: int = 20) -> dict[str, Any]:
    return {"id": "loan-in", "posted": _epoch(day), "amount": amount, "description": "PAYMENT"}


def _bank_payment(harness: Harness, connection_id: str, amount: str, *, loan_fed: bool) -> None:
    harness.use_payload(_payload([_checking_row(amount)], [] if loan_fed else None))
    harness.sync(connection_id)


def _match_cards(client: TestClient) -> list[dict[str, Any]]:
    response = client.get("/suggestions", params={"kind": "match"})
    assert response.status_code == 200, response.text
    return list(response.json())


def _matches(engine: Engine, expected_id: str) -> list[tuple[str, str | None]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT state, review_reason FROM matches WHERE expected_id = :e"
                " ORDER BY created_at"
            ),
            {"e": expected_id},
        ).all()
    return [(r[0], r[1]) for r in rows]


@pytest.mark.parametrize("loan_fed", [False, True])
def test_a_payment_off_by_cents_raises_a_payment_variations_card(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    loan_fed: bool,
) -> None:
    harness, connection_id, expected_id = _entered_loan_payment(
        client, monkeypatch, loan_fed=loan_fed
    )
    _bank_payment(harness, connection_id, "482.55", loan_fed=loan_fed)
    assert client.post("/matching/run").status_code == 200

    assert _matches(migrated_engine, expected_id) == [("proposed", "price_changed")]
    (card,) = _match_cards(client)
    assert card["draft"]["reason"] == "price_changed"
    assert Decimal(card["draft"]["expected_amount"]) == Decimal("-482.04")
    assert Decimal(card["draft"]["posted_amount"]) == Decimal("-482.55")
    assert card["headline"].endswith("0.51 more than scheduled")


def test_the_exact_amount_still_joins_on_its_own(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    harness, connection_id, expected_id = _entered_loan_payment(client, monkeypatch, loan_fed=False)
    _bank_payment(harness, connection_id, "482.04", loan_fed=False)
    assert client.post("/matching/run").status_code == 200

    assert _match_cards(client) == []
    assert _matches(migrated_engine, expected_id) == []
    (row,) = client.get("/transactions", params={"account": CHECKING}).json()["items"]
    assert (row["amount"], row["transfer_account_path"]) == ("-482.0400", LOAN)


def test_within_the_amount_match_it_settles_at_the_bank_amount(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    harness, connection_id, _ = _entered_loan_payment(
        client,
        monkeypatch,
        loan_fed=False,
        amount_match={"amount_match": "within", "within_amount": "1.00"},
    )
    _bank_payment(harness, connection_id, "482.55", loan_fed=False)
    assert client.post("/matching/run").status_code == 200

    assert _match_cards(client) == []
    (row,) = client.get("/transactions", params={"account": CHECKING}).json()["items"]
    assert (row["amount"], row["transfer_account_path"]) == ("-482.5500", LOAN)
    (loan,) = client.get("/transactions", params={"account": LOAN}).json()["items"]
    assert loan["amount"] == "482.5500"


def _rows(client: TestClient, account: str) -> list[tuple[str, str, str | None]]:
    response = client.get("/transactions", params={"account": account})
    assert response.status_code == 200, response.text
    return [
        (row["amount"], row["status"], row["transfer_account_path"] or row["category_path"])
        for row in response.json()["items"]
    ]


def _balance(client: TestClient, account: str) -> Decimal:
    accounts = client.get("/accounts", params={"include_balances": True}).json()
    return Decimal(next(a["balance"] for a in accounts if a["path"] == account))


def _decide(client: TestClient, card_id: str, decision: str) -> dict[str, Any]:
    response = client.post(f"/suggestions/{card_id}/decide", json={"decision": decision})
    assert response.status_code == 200, response.text
    return dict(response.json())


def _status(engine: Engine, tx_id: str) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text("SELECT status FROM transactions WHERE id = :t"), {"t": tx_id}
            ).scalar_one()
        )


def _run(client: TestClient) -> None:
    assert client.post("/matching/run").status_code == 200


def test_accept_without_a_loan_feed_turns_the_bank_row_into_the_payment(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    harness, connection_id, expected_id = _entered_loan_payment(client, monkeypatch, loan_fed=False)
    _bank_payment(harness, connection_id, "482.55", loan_fed=False)
    _run(client)
    (card,) = _match_cards(client)

    decided = _decide(client, card["id"], "accept")
    assert decided["match"]["state"] == "confirmed"
    assert decided["price_change_offer"]["to_amount"] == "-482.5500"
    # Each account counts the bank's amount once: the entry is void under
    # the bank row, which became the transfer to the loan.
    assert _rows(client, CHECKING) == [("-482.5500", "posted", LOAN)]
    assert _rows(client, LOAN) == [("482.5500", "posted", CHECKING)]
    assert _balance(client, CHECKING) == Decimal("-482.55")
    assert _status(migrated_engine, expected_id) == "void"

    # Undo reopens the entry pending, and the bank row is uncategorized again.
    response = client.post(f"/suggestions/{card['id']}/undo")
    assert response.status_code == 200, response.text
    assert sorted(_rows(client, CHECKING)) == [
        ("-482.0400", "pending", LOAN),
        ("-482.5500", "posted", "expenses.uncategorized"),
    ]
    assert _rows(client, LOAN) == [("482.0400", "pending", CHECKING)]


def test_accept_with_a_loan_feed_turns_the_bank_row_into_the_payment_too(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    harness, connection_id, expected_id = _entered_loan_payment(client, monkeypatch, loan_fed=True)
    _bank_payment(harness, connection_id, "482.55", loan_fed=True)
    _run(client)
    (card,) = _match_cards(client)
    _decide(client, card["id"], "accept")
    assert _status(migrated_engine, expected_id) == "void"
    # A loan's side never waits for the lender (decision 406): the bank row
    # is the transfer at once, as with no loan feed, and the lender's row of
    # the same amount joins it when it comes.
    assert _rows(client, LOAN) == [("482.5500", "posted", CHECKING)]

    harness.use_payload(_payload([_checking_row("482.55")], [_lender_row("482.55", 21)]))
    harness.sync(connection_id)
    _run(client)
    assert _rows(client, CHECKING) == [("-482.5500", "posted", LOAN)]
    assert _rows(client, LOAN) == [("482.5500", "posted", CHECKING)]
    assert _matches(migrated_engine, expected_id) == [("confirmed", "price_changed")]


def test_reject_changes_nothing(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    harness, connection_id, expected_id = _entered_loan_payment(client, monkeypatch, loan_fed=False)
    _bank_payment(harness, connection_id, "482.55", loan_fed=False)
    _run(client)
    (card,) = _match_cards(client)
    _decide(client, card["id"], "reject")
    _run(client)

    assert _match_cards(client) == []
    assert _matches(migrated_engine, expected_id) == [("rejected", "price_changed")]
    assert _status(migrated_engine, expected_id) == "pending"
    assert sorted(_rows(client, CHECKING)) == [
        ("-482.0400", "pending", LOAN),
        ("-482.5500", "posted", "expenses.uncategorized"),
    ]


def test_the_exact_amount_joins_with_a_loan_feed_too(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    harness, connection_id, expected_id = _entered_loan_payment(client, monkeypatch, loan_fed=True)
    _bank_payment(harness, connection_id, "482.04", loan_fed=True)
    _run(client)

    assert _match_cards(client) == []
    assert _matches(migrated_engine, expected_id) == []
    assert _rows(client, CHECKING) == [("-482.0400", "posted", LOAN)]


@pytest.mark.parametrize("amount", ["482.04", "482.55"])
def test_a_row_past_match_days_never_settles_on_its_own(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    amount: str,
) -> None:
    """Three days late with match_days=2: the join refuses both rows, the
    exact one too. Each is only proposed (decision 396), never settled by
    the score, though the score alone would make it certain."""
    harness, connection_id, expected_id = _entered_loan_payment(
        client,
        monkeypatch,
        loan_fed=False,
        amount_match={"amount_match": "within", "within_amount": "1.00", "match_days": "2"},
    )
    harness.use_payload(_payload([_checking_row(amount, day=23)], None))
    harness.sync(connection_id)
    _run(client)

    assert _status(migrated_engine, expected_id) == "pending"
    assert ("-482.0400", "pending", LOAN) in _rows(client, CHECKING)
    assert _matches(migrated_engine, expected_id) == [("proposed", "difference")]


def test_the_forecast_keeps_the_loan_leg_while_the_card_is_open(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    from purser import schedules
    from purser.db import get_sessionmaker

    harness, connection_id, _ = _entered_loan_payment(client, monkeypatch, loan_fed=False)
    _bank_payment(harness, connection_id, "482.55", loan_fed=False)
    _run(client)
    assert len(_match_cards(client)) == 1
    with get_sessionmaker()() as session:
        checking = schedules.forecast_account(session, account_ref=CHECKING, horizon_days=30)
        loan = schedules.forecast_account(session, account_ref=LOAN, horizon_days=30)
    # Checking counts the bank row, not the entry beside it; the loan's
    # leg stays until the card is decided.
    assert checking["coverage"]["matches_pending_net"] == Decimal("-482.04")
    assert "matches_pending_net" not in loan["coverage"]


@pytest.mark.parametrize("loan_fed", [False, True])
def test_a_recent_row_waits_for_the_other_leg_only_when_it_can_come(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    loan_fed: bool,
) -> None:
    harness, connection_id, expected_id = _entered_loan_payment(
        client, monkeypatch, loan_fed=loan_fed
    )
    pinned_clock.set(datetime(2026, 6, 21, 15, tzinfo=UTC))
    _bank_payment(harness, connection_id, "482.55", loan_fed=loan_fed)
    _run(client)

    assert _matches(migrated_engine, expected_id) == [("proposed", "price_changed")]
    # A loan never sends a row the transfer waits for, fed or not (decision
    # 406): the card shows at once. A side that does still waits
    # (``test_loan_transfer_side``'s savings case).
    assert len(_match_cards(client)) == 1


def test_the_lender_row_first_then_the_bank_row(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    harness, connection_id, expected_id = _entered_loan_payment(client, monkeypatch, loan_fed=True)
    harness.use_payload(_payload([], [_lender_row("482.55")]))
    harness.sync(connection_id)
    _run(client)
    # With a feed on both accounts the lender's row alone is no candidate
    # (#1474 review): the paying account's row is the card.
    assert _matches(migrated_engine, expected_id) == []

    harness.use_payload(_payload([_checking_row("482.55", 21)], [_lender_row("482.55")]))
    harness.sync(connection_id)
    _run(client)
    (card,) = _match_cards(client)
    assert Decimal(card["draft"]["posted_amount"]) == Decimal("-482.55")
    _decide(client, card["id"], "accept")
    assert _rows(client, CHECKING) == [("-482.5500", "posted", LOAN)]
    assert _rows(client, LOAN) == [("482.5500", "posted", CHECKING)]
    assert _status(migrated_engine, expected_id) == "void"


@pytest.mark.parametrize("first", ["match", "transfer_pair"])
def test_under_recommend_either_card_first_converges(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
    first: str,
) -> None:
    """The lender's row arrives while the bank row's proposal is open: the
    two rows are also a possible transfer (a ``transfer_pair`` card) beside
    the Payment variations card. Accepting either first ends with one
    transfer at the bank's amount and the entry settled."""
    harness, connection_id, expected_id = _entered_loan_payment(
        client, monkeypatch, loan_fed=True, auto_match="recommend"
    )
    pinned_clock.set(datetime(2026, 6, 21, 15, tzinfo=UTC))
    _bank_payment(harness, connection_id, "482.55", loan_fed=True)
    _run(client)
    pinned_clock.set(datetime(2026, 6, 22, 15, tzinfo=UTC))
    harness.use_payload(_payload([_checking_row("482.55")], [_lender_row("482.55", 21)]))
    harness.sync(connection_id)
    # Past the held row's wait: both cards are open.
    pinned_clock.set(datetime(2026, 6, 27, 15, tzinfo=UTC))
    _run(client)
    cards = {c["kind"]: c for c in client.get("/suggestions").json()}
    assert set(cards) == {"match", "transfer_pair"}

    second = "transfer_pair" if first == "match" else "match"
    _decide(client, cards[first]["id"], "accept")
    _run(client)
    open_cards = {c["kind"]: c for c in client.get("/suggestions").json()}
    if second in open_cards:
        _decide(client, open_cards[second]["id"], "accept")
        _run(client)

    assert client.get("/suggestions").json() == []
    assert _rows(client, CHECKING) == [("-482.5500", "posted", LOAN)]
    assert _rows(client, LOAN) == [("482.5500", "posted", CHECKING)]
    assert _status(migrated_engine, expected_id) == "void"


SECOND = "liabilities.second_loan"


def _second_payment(client: TestClient, amount: str, day: int) -> str:
    """Another loan paid from checking, by the same lender, entered too."""
    response = client.post(
        "/accounts", json={"name": "Second Loan", "type": "loan", "path": SECOND}
    )
    assert response.status_code == 201, response.text
    schedule_id = _transfer_schedule(
        client,
        name=None,
        payee=PAYEE,
        counterparty_account=SECOND,
        amount=f"-{amount}",
        autopost_policy="auto_post",
        day=day,
    )
    expected_id = _june_instance(schedule_id, day=day)
    due_entries.run_job()
    return expected_id


@pytest.mark.parametrize("second_day", [19, 21])
def test_two_transfers_off_by_cents_make_one_ambiguous_card(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    second_day: int,
) -> None:
    """Two loans paid from one checking account: a row near both is a
    question, whichever occurrence the pass decides first."""
    harness, connection_id, first_id = _entered_loan_payment(client, monkeypatch, loan_fed=False)
    second_id = _second_payment(client, "482.30", second_day)
    _bank_payment(harness, connection_id, "482.55", loan_fed=False)
    _run(client)

    proposals = _matches(migrated_engine, first_id) + _matches(migrated_engine, second_id)
    assert proposals == [("proposed", "ambiguous")]
    (card,) = _match_cards(client)
    assert card["draft"]["reason"] == "ambiguous"


@pytest.mark.parametrize("join_first", [True, False])
def test_a_row_exact_for_one_transfer_is_never_the_others_card(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    join_first: bool,
) -> None:
    """482.30 is exactly the second loan's payment and 0.26 off the first's:
    the first loan stands back from it. With a feed the import's join gives
    it to the second loan; a row with no feed provenance, which the join
    never takes, is still no card of the first loan's."""
    harness, connection_id, first_id = _entered_loan_payment(client, monkeypatch, loan_fed=False)
    second_id = _second_payment(client, "482.30", 20)
    if join_first:
        _bank_payment(harness, connection_id, "482.30", loan_fed=False)
    else:
        # A row the import's join has not seen (no feed provenance).
        _imported(client, migrated_engine, CHECKING, "-482.30", date(2026, 6, 20), payee=PAYEE)
    _run(client)

    assert _matches(migrated_engine, first_id) == []
    assert _match_cards(client) == []
    if join_first:
        assert ("-482.3000", "posted", SECOND) in _rows(client, CHECKING)
        assert _status(migrated_engine, second_id) == "posted"


def test_an_exact_row_the_join_refuses_on_payee_raises_a_card(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    """The bank words the payment its own way, at exactly the scheduled
    amount: the first receipt is not certain on the payee, so the join
    leaves it, and the transfer asks instead of counting it twice."""
    harness, connection_id, expected_id = _entered_loan_payment(client, monkeypatch, loan_fed=False)
    row = {**_checking_row("482.04"), "description": "ONLINE TRANSFER REF 99812"}
    harness.use_payload(_payload([row], None))
    harness.sync(connection_id)
    _run(client)

    assert _matches(migrated_engine, expected_id) == [("proposed", "payee")]
    (card,) = _match_cards(client)
    assert card["draft"]["reason"] == "payee"


def test_the_card_waits_while_the_row_s_other_account_has_a_feed(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    """Checking has no feed (its row came from a file) and the loan has
    one: the loan's own row can still come, so a recent row's card waits."""
    harness = Harness(client, monkeypatch)
    harness.use_payload(_payload([], []))
    connection_id = client.post("/connections", json={"setup_token": SETUP_TOKEN}).json()["id"]
    harness.sync(connection_id)
    response = client.post(
        f"/connections/{connection_id}/map",
        json={"external_id": "loan", "create": {"name": "loan", "type": "loan", "path": LOAN}},
    )
    assert response.status_code == 200, response.text
    response = client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": CHECKING}
    )
    assert response.status_code == 201, response.text
    schedule_id = _transfer_schedule(
        client,
        name=None,
        payee=PAYEE,
        counterparty_account=LOAN,
        amount="-482.04",
        autopost_policy="wait_for_match",
    )
    expected_id = _june_instance(schedule_id)
    pinned_clock.set(datetime(2026, 6, 21, 15, tzinfo=UTC))
    _imported(client, migrated_engine, CHECKING, "-482.55", date(2026, 6, 20), payee=PAYEE)
    _run(client)

    assert _matches(migrated_engine, expected_id) == [("proposed", "price_changed")]
    assert _match_cards(client) == []


def test_with_a_loan_feed_an_exact_row_the_join_refuses_is_the_card(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    """An exact row the join refuses on its payee is the transfer's only
    receipt even with a loan feed (decision 406: the loan's own row is never
    waited for), so it is the card; accepted, it is the transfer, and the
    lender's row of the same amount joins it."""
    harness, connection_id, _ = _entered_loan_payment(client, monkeypatch, loan_fed=True)
    row = {**_checking_row("482.04"), "description": "ONLINE TRANSFER REF 99812"}
    harness.use_payload(_payload([row], []))
    harness.sync(connection_id)
    _run(client)
    (card,) = _match_cards(client)
    _decide(client, card["id"], "accept")

    harness.use_payload(_payload([row], [_lender_row("482.04", 21)]))
    harness.sync(connection_id)
    _run(client)

    assert client.get("/suggestions").json() == []
    assert _rows(client, CHECKING) == [("-482.0400", "posted", LOAN)]
    assert _rows(client, LOAN) == [("482.0400", "posted", CHECKING)]


def test_under_recommend_the_only_receipt_asks_for_approval(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    """Recommend: nothing joins on its own, and the bank row of a payment to
    an account with no feed is the transfer's only receipt, so the certain
    row is a card waiting for approval rather than a second count."""
    harness, connection_id, expected_id = _entered_loan_payment(
        client, monkeypatch, loan_fed=False, auto_match="recommend"
    )
    _bank_payment(harness, connection_id, "482.04", loan_fed=False)
    _run(client)

    assert _matches(migrated_engine, expected_id) == [("proposed", "recommend")]
    (card,) = _match_cards(client)
    _decide(client, card["id"], "accept")
    assert _rows(client, CHECKING) == [("-482.0400", "posted", LOAN)]
    assert _rows(client, LOAN) == [("482.0400", "posted", CHECKING)]
