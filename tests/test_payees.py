"""Completing a payee (#1591, decision 431, DESIGN §9): ``GET /payees``.

Every matching test runs on both sources of the decrypted names: the search
text cache, and the decrypting path used until the cache is built. Synthetic
data only.
"""

import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import assets, reconciliation, rules, starting_balance
from purser import ledger as ledger_service
from purser.core import ledger as core
from purser.feed import trueup
from purser.ledger.payees import resolve_payee
from purser.models import AuditLog
from purser.search import textcache
from tests.conftest import today
from tests.test_brokerage_trades import _deposit, _feed_broker, _fetch, _sf, _snapshot
from tests.test_starting_balance import _fed

CHECKING = "assets.everyday"
CARD = "liabilities.card"


@pytest.fixture(params=["cache", "decrypt"])
def ledger(request: pytest.FixtureRequest, admin_client: TestClient) -> Iterator[TestClient]:
    """Two accounts and three categories, on one source of the names."""
    textcache.reset()
    for endpoint, name, type_, path in (
        ("/accounts", "Everyday", "checking", CHECKING),
        ("/accounts", "Card", "credit_card", CARD),
        ("/categories", "Dining", "category_expense", "expenses.dining"),
        ("/categories", "Groceries", "category_expense", "expenses.groceries"),
        ("/categories", "Pay", "category_income", "income.pay"),
    ):
        created = admin_client.post(endpoint, json={"name": name, "type": type_, "path": path})
        assert created.status_code == 201, created.text
    if request.param == "cache":
        textcache.warm()
    yield admin_client
    assert (textcache.ready() is not None) == (request.param == "cache")
    textcache.reset()


def _add(
    client: TestClient,
    payee: str,
    *,
    account: str = CHECKING,
    category: str = "expenses.dining",
    amount: str = "-10.00",
    days_ago: int = 1,
    status: str = "posted",
) -> str:
    created = client.post(
        "/transactions",
        json={
            "account": account,
            "category": category,
            "amount": amount,
            "date": str(today() - timedelta(days=days_ago)),
            "payee": payee,
            "status": status,
        },
    )
    assert created.status_code == 201, created.text
    return str(created.json()["id"])


def _items(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    answer = client.get("/payees", params=params)
    assert answer.status_code == 200, answer.text
    items: list[dict[str, Any]] = answer.json()["items"]
    return items


def _names(client: TestClient, **params: Any) -> list[str]:
    return [item["payee"] for item in _items(client, **params)]


def test_a_payee_matches_by_its_start_and_by_the_start_of_a_word(ledger: TestClient) -> None:
    for name in ("Blue Harbor Cafe", "Old Blue Diner", "Café Blériot", "Bluebird Books"):
        _add(ledger, name)
    # The start of the name before the start of a later word, whatever the case.
    assert _names(ledger, q="blue") == ["Blue Harbor Cafe", "Bluebird Books", "Old Blue Diner"]
    assert _names(ledger, q="BLUE H") == ["Blue Harbor Cafe"]
    assert _names(ledger, q="harbor c") == ["Blue Harbor Cafe"]
    # Accents fold as in search, and the name keeps its spelling.
    assert _names(ledger, q="cafe") == ["Café Blériot", "Blue Harbor Cafe"]
    # Inside a word is not a match; punctuation alone matches nothing.
    assert _names(ledger, q="bird") == []
    assert _names(ledger, q="*") == []


def test_count_and_last_used_and_the_most_used_first(ledger: TestClient) -> None:
    for days_ago in (9, 5, 30):
        _add(ledger, "Maple Market", days_ago=days_ago)
    _add(ledger, "Maple Bakery", days_ago=2)
    _add(ledger, "Maple Alehouse", days_ago=3)
    assert _items(ledger, q="map") == [
        {
            "payee": name,
            "count": count,
            "last_used": str(today() - timedelta(days=days_ago)),
            "category": None,
        }
        for name, count, days_ago in (
            ("Maple Market", 3, 5),
            ("Maple Bakery", 1, 2),
            ("Maple Alehouse", 1, 3),
        )
    ]


def test_no_text_lists_the_most_used_and_limit_bounds_it(ledger: TestClient) -> None:
    for i in range(10):
        _add(ledger, f"Shop {i}", days_ago=i + 1)
    assert _names(ledger) == [f"Shop {i}" for i in range(8)]
    assert _names(ledger, q="  ") == _names(ledger)
    assert _names(ledger, limit=2) == ["Shop 0", "Shop 1"]
    assert ledger.get("/payees", params={"limit": 0}).status_code == 422
    assert ledger.get("/payees", params={"limit": 51}).status_code == 422


def test_the_accounts_own_payees_come_first(ledger: TestClient) -> None:
    for _ in range(3):
        _add(ledger, "Pine Grocer", account=CARD)
    _add(ledger, "The Pine Room")
    assert _names(ledger, q="pine") == ["Pine Grocer", "The Pine Room"]
    # First by the account, even over a better match; the count stays the ledger's.
    ranked = _items(ledger, q="pine", account=CHECKING)
    assert [(i["payee"], i["count"]) for i in ranked] == [("The Pine Room", 1), ("Pine Grocer", 3)]
    account_id = next(a["id"] for a in ledger.get("/accounts").json() if a["path"] == CHECKING)
    assert _items(ledger, q="pine", account=account_id) == ranked
    assert ledger.get("/payees", params={"account": "assets.nowhere"}).status_code == 404
    assert ledger.get("/payees", params={"account": str(uuid.uuid4())}).status_code == 404


def test_the_category_last_used_in_that_account(ledger: TestClient) -> None:
    _add(ledger, "Corner Store", category="expenses.dining", days_ago=3)
    _add(ledger, "Corner Store", category="expenses.groceries", days_ago=2)
    _add(ledger, "Corner Store", category="expenses.dining", account=CARD, days_ago=1)
    _add(ledger, "Corner Cinema", account=CARD)

    def categories(**params: Any) -> dict[str, str | None]:
        return {i["payee"]: i["category"] for i in _items(ledger, q="corner", **params)}

    assert categories(account=CHECKING) == {
        "Corner Store": "expenses.groceries",
        "Corner Cinema": None,  # never used in this account
    }
    assert categories(account=CARD)["Corner Store"] == "expenses.dining"
    assert categories() == {"Corner Store": None, "Corner Cinema": None}


def test_uncategorized_is_not_a_category_to_offer(ledger: TestClient) -> None:
    made = ledger.post(
        "/categories",
        json={
            "name": "Uncategorized",
            "type": "category_expense",
            "path": "expenses.uncategorized",
        },
    )
    assert made.status_code in (201, 409, 422), made.text
    _add(ledger, "Lone Kiosk", category="expenses.uncategorized")
    assert _items(ledger, q="lone", account=CHECKING)[0]["category"] is None


def test_voided_rows_are_not_counted(ledger: TestClient) -> None:
    _add(ledger, "Harbor Tools")
    for status in ("posted", "pending"):
        gone = _add(ledger, "Harbor Tools", status=status)
        assert ledger.post(f"/transactions/{gone}/void", json={}).status_code == 200
        only = _add(ledger, f"Harbor {status}", status=status)
        assert ledger.post(f"/transactions/{only}/void", json={}).status_code == 200
    assert [(i["payee"], i["count"]) for i in _items(ledger, q="harbor")] == [("Harbor Tools", 1)]


def test_a_corrected_row_counts_once_under_its_new_payee(ledger: TestClient) -> None:
    row = _add(ledger, "Fern Suplies")
    fixed = ledger.patch(f"/transactions/{row}", json={"payee": "Fern Supplies"})
    assert fixed.status_code == 200, fixed.text
    assert [(i["payee"], i["count"]) for i in _items(ledger, q="fern")] == [("Fern Supplies", 1)]


def test_plans_are_not_uses(ledger: TestClient) -> None:
    _add(ledger, "Rowan Roofing", status="expected", days_ago=-5)
    assert _names(ledger, q="rowan") == []


def test_a_manual_transaction_waiting_for_its_bank_row_is_a_use(ledger: TestClient) -> None:
    """The next one of a payee just entered by hand completes before the bank posts it."""
    _add(ledger, "Tansy Bakery", status="expected", days_ago=0)
    assert [(i["payee"], i["count"]) for i in _items(ledger, q="tansy")] == [("Tansy Bakery", 1)]


# Every name Purser gives a row it makes itself, and the one a file's opening
# balance comes with.
GENERATED = {
    assets.PAYEE,
    assets.LOAN_PAYEE,
    assets.CAPITAL_PAYEE,
    reconciliation.ASSET_PAYEE,
    reconciliation.LOAN_PAYEE,
    reconciliation.PAYEE,
    starting_balance.PAYEE,
    trueup.PAYEE,
    "Opening Balance",
}


def _one_of_each(client: TestClient, session: Session) -> str:
    """A row of every kind Purser makes, each from the code that makes it;
    returns the id of the checking account's reconciliation adjustment."""

    def posted(url: str, **body: Any) -> dict[str, Any]:
        answer = client.post(url, json=body)
        assert answer.status_code in (200, 201), answer.text
        made: dict[str, Any] = answer.json()
        return made

    day = str(today())
    house, loan = (
        posted("/accounts", name=name, type=type_, path=path)["id"]
        for name, type_, path in (
            ("House", "property", "assets.house"),
            ("Car loan", "loan", "liabilities.car_loan"),
        )
    )
    for owned in (house, loan):
        undone = posted(f"/accounts/{owned}/value-changes", as_of=day, amount="-900.00")
        posted(f"/accounts/{owned}/value-changes", as_of=day, amount="-50.00")
        # An undone one leaves its last row, at zero, in the register.
        posted(f"/value-changes/{undone['transaction_id']}/reverse")
        posted(f"/accounts/{owned}/reconcile", as_of=day, statement_balance="-700.00")
    posted(f"/accounts/{house}/value-changes", as_of=day, amount="80.00", kind="capital")
    listed = client.get("/accounts").json()
    checking = next(a["id"] for a in listed if a["path"] == CHECKING)
    adjusted = posted(f"/accounts/{checking}/reconcile", as_of=day, statement_balance="12.00")

    fed, _ = _fed(session, bank_balance="75.00", rows=[(3, Decimal("-5.00"), core.Status.POSTED)])
    starting_balance.set_from_bank(session, account_id=fed.id, actor_token_id=None)
    broker, connection = _feed_broker(session)
    _deposit(session, broker, "1500.00", today() - timedelta(days=3))
    raw = _fetch(session, connection)
    _snapshot(session, broker, raw, [("S0", "1000.00")])
    report = _sf("1500.00", on=raw.fetched_at.date(), holdings=[("S0", "1000.00")])
    trueup.true_up(session, account=broker, sf_account=report, raw_fetch=raw, stale_days=4)
    # As a file import books one (qif_import, quicken_investments).
    ledger_service.create_flat_transaction(
        session,
        account_ref=CARD,
        category_ref=str(ledger_service.opening_balances_account(session).id),
        amount=Decimal("-20.00"),
        date=today(),
        payee_name="Opening Balance",
        requested_status=core.Status.POSTED,
        origin=core.Origin.IMPORT,
        token=None,
        system_leg=True,
    )
    session.commit()
    return str(adjusted["adjustment_tx_id"])


def test_the_names_purser_gives_its_own_rows_are_not_offered(
    ledger: TestClient, db_session: Session
) -> None:
    _add(ledger, "Balance Yoga")
    adjustment = _one_of_each(ledger, db_session)
    register = ledger.get("/transactions", params={"limit": 200}).json()["items"]
    assert {row["payee"] for row in register} >= GENERATED
    # "Synthetic Payee" is the bank row the starting balance stands before.
    assert set(_names(ledger, limit=50)) == {"Balance Yoga", "Synthetic Payee"}
    assert _names(ledger, q="balance") == ["Balance Yoga"]
    assert _names(ledger, q="balance", account=CHECKING) == ["Balance Yoga"]

    # A new category leaves Purser's name on the adjustment; a new payee is a person's.
    patched = ledger.patch(f"/transactions/{adjustment}", json={"category": "expenses.dining"})
    assert patched.status_code == 200, patched.text
    assert _names(ledger, q="balance") == ["Balance Yoga"]
    patched = ledger.patch(f"/transactions/{adjustment}", json={"payee": "Balance Cafe"})
    assert patched.status_code == 200, patched.text
    assert _names(ledger, q="balance") == ["Balance Cafe", "Balance Yoga"]


def test_a_generated_name_someone_also_entered_is_offered_for_their_rows(
    ledger: TestClient, db_session: Session
) -> None:
    _one_of_each(ledger, db_session)
    for name in GENERATED:
        _add(ledger, name, days_ago=4)
    offered = {i["payee"]: (i["count"], i["last_used"]) for i in _items(ledger, limit=50)}
    offered.pop("Synthetic Payee")
    assert offered == {name: (1, str(today() - timedelta(days=4))) for name in GENERATED}


def test_payees_a_rename_merged_are_one(ledger: TestClient, db_session: Session) -> None:
    _add(ledger, "SQ *GLEN COFFEE 0042", days_ago=2)
    _add(ledger, "Glen Coffee", days_ago=6)
    raw = resolve_payee(db_session, "SQ *GLEN COFFEE 0042")
    friendly = resolve_payee(db_session, "Glen Coffee")
    rules.alias_payee(db_session, source_id=raw.id, target_id=friendly.id, token=None)
    db_session.commit()
    [item] = _items(ledger, q="glen", account=CHECKING)
    assert item == {
        "payee": "Glen Coffee",
        "count": 2,
        "last_used": str(today() - timedelta(days=2)),
        "category": "expenses.dining",
    }
    assert _names(ledger, q="sq") == []


def test_renaming_a_payee_that_has_aliases_moves_them_too(
    ledger: TestClient, db_session: Session
) -> None:
    """A payee renamed twice: every name it ever had stays in one alias
    group, which payee memory, a rule's payee scope and split cards read
    (#1609)."""
    raw, friendly, final = (
        resolve_payee(db_session, name)
        for name in ("SQ *GLEN COFFEE 0042", "Glen Coffee", "Glen Coffee Roasters")
    )
    rules.alias_payee(db_session, source_id=raw.id, target_id=friendly.id, token=None)
    rules.alias_payee(db_session, source_id=friendly.id, target_id=final.id, token=None)
    for payee in (raw, friendly, final):
        assert set(rules.alias_group(db_session, payee.id)) == {raw.id, friendly.id, final.id}
    db_session.expire_all()
    assert (raw.merged_into_id, friendly.merged_into_id) == (final.id, final.id)
    entry = db_session.execute(
        select(AuditLog)
        .where(AuditLog.action == "payee.merge", AuditLog.entity_id == friendly.id)
        .order_by(AuditLog.seq.desc())
        .limit(1)
    ).scalar_one()
    assert entry.before_after["after"] == {
        "merged_into_id": str(final.id),
        "moved_aliases": [str(raw.id)],
    }


def test_any_reader_gets_the_same_payees_and_no_reader_none(
    ledger: TestClient, client: TestClient
) -> None:
    """Purser has no per-account access: the ``read`` scope is the whole rule."""
    _add(ledger, "Quarry Gym")
    _add(ledger, "Quarry Books", account=CARD)

    def token(scopes: list[str]) -> dict[str, str]:
        made = ledger.post("/tokens", json={"name": "-".join(scopes), "scopes": scopes})
        assert made.status_code == 201, made.text
        return {"Authorization": f"Bearer {made.json()['token']}"}

    reader, writer = token(["read"]), token(["write"])
    as_admin = ledger.get("/payees?q=quarry").json()
    assert len(as_admin["items"]) == 2

    added = ledger.post("/users", json={"email": "member@example.com", "role": "member"})
    assert added.status_code == 201, added.text
    ledger.cookies.clear()
    assert ledger.get("/payees?q=quarry").status_code == 401
    assert ledger.get("/payees?q=quarry", headers=writer).status_code == 403
    assert ledger.get("/payees?q=quarry", headers=reader).json() == as_admin

    chosen = {"code": added.json()["reset_code"], "new_password": "synthetic-member-pass"}
    reset = ledger.post("/auth/password/reset", json={"email": "member@example.com", **chosen})
    assert reset.status_code in (200, 204), reset.text
    signed_in = ledger.post(
        "/auth/login",
        json={"email": "member@example.com", "password": chosen["new_password"]},
    )
    assert signed_in.status_code == 200, signed_in.text
    assert ledger.get("/payees?q=quarry").json() == as_admin


def test_a_withheld_payee_is_a_reference(ledger: TestClient) -> None:
    _add(ledger, "Willow Vet")
    answer = ledger.get("/payees", params={"q": "willow", "withhold": "payee"}).json()
    assert answer["withheld"] == ["payee"]
    assert answer["items"][0]["payee"].startswith("py_")
    assert "Willow" not in str(answer)


def test_correct_display_name_keeps_posted_history_and_matches_a_later_bank_row(
    ledger: TestClient, db_session: Session
) -> None:
    import json

    from purser import crypto, schedules
    from purser.feed.importer import import_fetch
    from purser.models import Connection, RawFetch, Schedule, Transaction
    from tests.test_feed import _old_tx, payload_of

    original = "Bay & Pine Supply"
    corrected = "BayPine Supply"
    alias = "POS BAY AND PINE 305"
    pt = _add(ledger, original, days_ago=8)
    at = _add(ledger, alias, days_ago=7)
    _add(ledger, "North Bookshop")
    raw, friendly = (resolve_payee(db_session, name) for name in (alias, original))
    rules.alias_payee(db_session, source_id=raw.id, target_id=friendly.id, token=None)
    connection = Connection(provider="simplefin", status="active")
    db_session.add(connection)
    db_session.flush()
    account = ledger_service.resolve_account(db_session, CHECKING)
    account.connection_id = connection.id
    account.external_id = "Demo Checking"
    db_session.commit()

    def bank_row(days_ago: int) -> Transaction:
        raw_fetch = RawFetch(
            connection_id=connection.id,
            content_hash=f"synthetic-bank-fetch-{days_ago}",
            payload_enc=crypto.encrypt(json.dumps(payload_of([_old_tx(days_ago, desc=alias)]))),
        )
        db_session.add(raw_fetch)
        db_session.flush()
        stats = import_fetch(db_session, raw_fetch)
        assert stats["imported"] == 1, stats
        tx = db_session.scalars(
            select(Transaction).where(Transaction.source_fetch_id == raw_fetch.id)
        ).one()
        db_session.commit()
        return tx

    bank = bank_row(6)
    schedule = ledger.post(
        "/schedules",
        json={
            "account": CHECKING,
            "category": "expenses.dining",
            "payee": alias,
            "rrule": "FREQ=WEEKLY",
            "amount": "-10.00",
            "autopost_policy": "wait_for_match",
            "dtstart": today().isoformat(),
        },
    )
    assert schedule.status_code == 201, schedule.text
    schedule_url = f"/schedules/{schedule.json()['id']}"

    def history() -> list[tuple[Any, ...]]:
        return [
            tuple(row)
            for row in db_session.execute(
                select(
                    Transaction.id,
                    Transaction.stable_id,
                    Transaction.payee_id,
                    Transaction.description,
                    Transaction.reverses_id,
                )
                .where(Transaction.status == "posted")
                .order_by(Transaction.id)
            )
        ]

    before = history()
    db_session.commit()
    [item] = ledger.get("/payees/manage", params={"q": "pos bay"}).json()
    assert item == {"id": str(friendly.id), "payee": original, "aliases": 1, "corrected": False}
    url = f"/payees/{item['id']}/display-name"
    assert (
        ledger.patch(url, json={"expected": original, "payee": "North Bookshop"}).status_code == 409
    )
    correction = {"expected": original, "payee": corrected}
    change = ledger.patch(url, json=correction, params={"withhold": "payee"})
    assert change.status_code == 200, change.text
    assert change.json()["id"] == item["id"]
    assert change.json()["payee"].startswith("py_")
    retry = ledger.patch(url, json=correction)
    assert retry.status_code == 200, retry.text
    assert retry.json()["payee"] == corrected
    assert history() == before
    db_session.expire_all()
    assert resolve_payee(db_session, original).id == friendly.id
    assert resolve_payee(db_session, corrected).id == friendly.id
    assert resolve_payee(db_session, alias).id == raw.id
    db_session.commit()

    for tx_id in (pt, at, str(bank.stable_id)):
        assert ledger.get(f"/transactions/{tx_id}").json()["payee"] == corrected
    assert ledger.get(f"/transactions/{bank.stable_id}").json()["description"] == alias
    assert _names(ledger, q="baypine") == [corrected]
    search = ledger.get("/transactions", params={"q": "payee:BayPine", "status": "posted"})
    assert search.status_code == 200, search.text
    ids = {pt, at, str(bank.stable_id)}
    assert {row["id"] for row in search.json()["items"]} == ids
    [redacted] = _items(ledger, q="baypine", withhold="payee")
    ref_search = ledger.get(
        "/transactions", params={"q": f"payee:{redacted['payee']}", "status": "posted"}
    )
    assert {row["id"] for row in ref_search.json()["items"]} == ids
    s = ledger.get(schedule_url).json()
    assert s["payee"] == s["name"] == corrected
    assert schedules.schedule_payee(db_session.get(Schedule, uuid.UUID(s["id"]))) == alias
    db_session.commit()
    edited = ledger.patch(schedule_url, json={"payee": corrected, "memo": "Office supplies"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["name"] == "Office supplies"
    assert edited.json()["payee"] == corrected
    db_session.expire_all()
    rule = db_session.get(Schedule, uuid.UUID(s["id"]))
    assert rule is not None and rule.payee_id == raw.id
    db_session.commit()
    future = bank_row(4)
    assert future.payee_id == raw.id
    assert ledger.get(f"/transactions/{future.stable_id}").json()["payee"] == corrected
    assert ledger.get(f"/transactions/{future.stable_id}").json()["description"] == alias

    # Writing a variant on a single row never edits the group's label.
    _add(ledger, "BAYPINE SUPPLY", days_ago=2)
    assert _names(ledger, q="baypine") == [corrected]
    assert ledger.patch(url, json={"expected": original, "payee": "Other Name"}).status_code == 409
    restored = ledger.patch(url, json={"expected": corrected, "payee": None})
    assert restored.status_code == 200, restored.text
    assert restored.json()["payee"] == original
    assert ledger.get(f"/transactions/{at}").json()["payee"] == alias
    assert ledger.get(schedule_url).json()["payee"] == alias
    assert _names(ledger, q="baypine") == []

    changes = db_session.scalars(
        select(AuditLog)
        .where(AuditLog.entity_id == friendly.id, AuditLog.action == "payee.display_name")
        .order_by(AuditLog.seq)
    ).all()
    assert len(changes) == 2
    assert changes[0].before_after == {
        "before": {"payee": original, "corrected": False},
        "after": {"payee": corrected, "corrected": True},
    }
    assert all(change.actor_token_id for change in changes)
