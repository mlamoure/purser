"""The register's and the search's order, and the ``sort`` parameter (#1589).

``GET /transactions`` answers newest first (decision 37's order: date, then
creation, then id). ``sort`` and ``direction`` order the same rows by another
column. Every expected order here is worked out in Python from the values the
rows themselves carry, so the SQL keys cannot drift from what a client shows.
Synthetic data only.
"""

import json
import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import balances, db
from purser.api.app import create_app
from purser.core.search_query import fold
from purser.ledger import (
    CATEGORY_TYPES,
    SortDirection,
    SortKey,
    capital_account,
    opening_balances_account,
    resolve_account,
    revaluation_account,
    search_transactions,
    securities_account,
    split_clearing_account,
)
from purser.models import Account, Posting, RawFetch, Transaction
from purser.search import textcache
from tests.conftest import today
from tests.register_scale_seed import _Writer, add_splits, seed
from tests.test_agent_ui_live import _browser
from tests.test_live import _ready

ACCOUNT = "assets.sorted_checking"
VIEWS: list[dict[str, Any]] = [
    {},
    {"status": ["pending", "posted", "unmatched"]},
    {"status": "unmatched"},
    {"status": ["pending", "posted", "expected", "void"], "include_voided": True},
]


@pytest.fixture
def ledger(admin_client: TestClient) -> tuple[TestClient, dict[str, str]]:
    """A small fed ledger: bank rows, corrections, transfers, splits, manual
    transactions and file history."""
    with db.get_sessionmaker()() as session:
        seeded = seed(session, big=700, mid=500, others=2, small=40, fetches_per_day=1)
        big, line = seeded.big, seeded.others[0]
        # A row the bank still has pending: the seed has none at this size.
        writer = _Writer(session)
        fetch = session.scalars(select(RawFetch.id).order_by(RawFetch.fetched_at.desc())).first()
        spending = resolve_account(session, "expenses.bench_spending")
        writer.row(
            day=today(),
            status="pending",
            origin="import",
            legs=[(big.id, Decimal("-8.25")), (spending.id, Decimal("8.25"))],
            fetch=fetch,
            content_hash="sorted-pending",
        )
        writer.flush()
        balances.mark_dirty(session, today())
        session.commit()
        paths = {"": "", "big": big.path, "line": line.path, "category": "expenses.bench_spending"}
        assert add_splits(admin_client, big, every=9, account_line=line.path)
    return admin_client, paths


def _account(client: TestClient) -> None:
    for path, body in (
        ("/accounts", {"name": "Sorted", "type": "checking", "path": ACCOUNT}),
        ("/categories", {"name": "Food", "type": "category_expense", "path": "expenses.food"}),
    ):
        response = client.post(path, json=body)
        assert response.status_code == 201, response.text


def _spend(
    client: TestClient, amount: str, payee: str | None = None, category: str = "expenses.food"
) -> None:
    response = client.post(
        "/transactions",
        json={
            "account": ACCOUNT,
            "category": category,
            "amount": amount,
            "date": today().isoformat(),
            "status": "posted",
            "payee": payee,
        },
    )
    assert response.status_code == 201, response.text


def _get(client: TestClient, **params: Any) -> dict[str, Any]:
    response = client.get("/transactions", params=params)
    assert response.status_code == 200, response.text
    return dict(response.json())


def _shown(row: dict[str, Any]) -> Decimal | None:
    """The amount every app shows for a row of a list read with no account
    (decision 437): a transfer, which the API gives as the amount moved, is
    money out. ``acrossAccountsRow`` in ``frontend/src/lib/transfers.ts``."""
    amount = None if row["amount"] is None else Decimal(row["amount"])
    moved = row["is_transfer"] and row["transfer_account_path"] and not row["split_account_path"]
    return -amount if moved and amount is not None and amount > 0 else amount


def _all(client: TestClient, limit: int = 200, **params: Any) -> list[dict[str, Any]]:
    """Every row the filters select, page by page."""
    rows: list[dict[str, Any]] = []
    while True:
        page = _get(client, **params, limit=limit, offset=len(rows))
        rows += page["items"]
        assert page["total"] is None or page["has_more"] is (len(rows) < page["total"])
        if not page["has_more"]:
            assert page["total"] in (None, len(rows))
            for row in rows:
                amount = None if row["amount"] is None else Decimal(row["amount"])
                row["shown"] = amount if "account" in params else _shown(row)
            return rows


def _newest_first(rows: list[dict[str, Any]]) -> list[str]:
    """The rows' public ids in the register's order, from the database's own
    date, creation time and row id."""
    with db.get_sessionmaker()() as session:
        keys = {
            str(stable_id): key
            for stable_id, *key in session.execute(
                select(
                    Transaction.stable_id, Transaction.date, Transaction.created_at, Transaction.id
                ).where(
                    Transaction.stable_id.in_([uuid.UUID(row["id"]) for row in rows]),
                    Transaction.is_reversal.is_(False),
                    ~Transaction.id.in_(
                        select(Transaction.reverses_id).where(Transaction.reverses_id.is_not(None))
                    ),
                )
            )
        }
    return sorted((row["id"] for row in rows), key=lambda i: keys[i], reverse=True)


def test_the_default_order_is_newest_first(ledger: tuple[TestClient, dict[str, str]]) -> None:
    client, paths = ledger
    for path in paths.values():
        account = {"account": path} if path else {}
        for view in VIEWS:
            rows = _all(client, **account, **view)
            assert len(rows) > 1, (path, view)
            assert [row["id"] for row in rows] == _newest_first(rows)


SORTS: tuple[SortKey, ...] = ("date", "amount", "category", "cleared", "payee")
DIRECTIONS: tuple[SortDirection, ...] = ("asc", "desc")
CLEARED = {"not_cleared": 0, "pending": 1}


def _value(row: dict[str, Any], sort: str, names: dict[str, str]) -> Any:
    """What the row shows in the column, None for nothing. ``names``: a
    category's name by its path, which is what the row carries."""
    if sort == "amount":
        return row["shown"]
    if sort == "category":
        path = row["category_path"]
        # A split loan payment carries its interest category, but a client
        # shows the other account there, as for any transfer. A system
        # account (not in ``names``) is never shown by its name.
        return None if path not in names or row["is_transfer"] else (fold(names[path]), path)
    if sort == "cleared":
        return CLEARED.get(row["clearing_status"], 2)
    return None if row["payee"] is None else (fold(row["payee"]), row["payee"])


def _names() -> dict[str, str]:
    """Every category's name by its path: what ``GET /categories`` lists."""
    with db.get_sessionmaker()() as session:
        return {
            path: name
            for path, name in session.execute(
                select(Account.path, Account.name).where(Account.type.in_(CATEGORY_TYPES))
            )
        }


def _expected(
    rows: list[dict[str, Any]], sort: str, direction: str, names: dict[str, str]
) -> list[str]:
    """``rows`` (newest first) in the asked order: ties newest first, rows
    with no value last."""
    if sort == "date":
        ids = [row["id"] for row in rows]
        return ids if direction == "desc" else ids[::-1]
    valued = [row for row in rows if _value(row, sort, names) is not None]
    # Stable, reversed or not: ties keep the newest-first order.
    ordered = sorted(valued, key=lambda row: _value(row, sort, names), reverse=direction == "desc")
    return [row["id"] for row in (*ordered, *(r for r in rows if _value(r, sort, names) is None))]


def _check(client: TestClient, limit: int = 97, **params: Any) -> dict[str, set[Any]]:
    """Every sort of one read, both ways and page by page, against its
    default order over REST; returns the values each column held. The orders
    are read from the service: filling in every page's rows would be most of
    the test (``test_sorted_pages_over_rest`` reads them)."""
    rows = _all(client, **params)
    names = _names()
    statuses = params.get("status")
    with db.get_sessionmaker()() as session:
        for sort in SORTS:
            for direction in DIRECTIONS:
                ids: list[str] = []
                total = None
                while total is None or len(ids) < total:
                    page, total = search_transactions(
                        session,
                        account_ref=params.get("account"),
                        q=params.get("q"),
                        statuses=[statuses] if isinstance(statuses, str) else statuses,
                        include_voided=params.get("include_voided", False),
                        limit=limit,
                        offset=len(ids),
                        sort=sort,
                        direction=direction,
                    )
                    assert page or total == len(ids), (params, sort, direction)
                    ids += [str(t.stable_id) for t in page]
                assert ids == _expected(rows, sort, direction, names), (params, sort, direction)
    return {sort: {_value(row, sort, names) for row in rows} for sort in SORTS[1:]}


def test_sorted_pages_over_rest(ledger: tuple[TestClient, dict[str, str]]) -> None:
    """The parameters reach the read, the paging fields hold, and each row is
    the one the default order answers, its balance in date order included."""
    client, paths = ledger
    params = {"account": paths["big"], "start": (today() - timedelta(days=200)).isoformat()}
    rows = _all(client, **params)
    by_id = {row["id"]: row for row in rows}
    assert len(rows) > 60 and any(row["balance"] for row in rows)
    for sort in SORTS:
        for direction in DIRECTIONS:
            ordered = _all(client, limit=60, **params, sort=sort, direction=direction)
            assert [row["id"] for row in ordered] == _expected(rows, sort, direction, _names())
            assert all(row == by_id[row["id"]] for row in ordered)


@pytest.mark.parametrize("scope", ["", "big", "line", "category"])
def test_every_column_sorts_both_ways(
    ledger: tuple[TestClient, dict[str, str]], scope: str
) -> None:
    client, paths = ledger
    account = {"account": paths[scope]} if scope else {}
    seen: dict[str, set[Any]] = {sort: set() for sort in SORTS[1:]}
    for view in VIEWS:
        for sort, values in _check(client, **account, **view).items():
            seen[sort] |= values
    if scope in ("", "big"):
        # The ledger holds what the orders are about: rows with no payee and
        # no category (transfers, splits), every clearing group, both signs.
        assert None in seen["payee"] and None in seen["category"]
        assert seen["cleared"] == {0, 1, 2}
        amounts = [a for a in seen["amount"] if a is not None]
        assert min(amounts) < 0 < max(amounts)


@pytest.fixture
def text_cache() -> Iterator[None]:
    yield
    textcache.reset()


def test_a_search_sorts_with_and_without_the_text_cache(
    ledger: tuple[TestClient, dict[str, str]], text_cache: None
) -> None:
    client, paths = ledger
    searches = [
        {"q": "synthetic 7"},
        {"q": "-merchant", "account": paths["big"]},
        {"q": "purchase amount:>50", "account": paths["big"]},
        {"q": "is:debit"},
    ]
    for params in searches:
        textcache.reset()
        _check(client, **params)
        textcache.warm()
        _check(client, **params)


def test_a_sorted_page_without_its_count(ledger: tuple[TestClient, dict[str, str]]) -> None:
    client, paths = ledger
    params = {"account": paths["big"], "sort": "amount", "direction": "asc"}
    counted = _all(client, limit=60, **params)
    assert _all(client, limit=60, **params, include_total=False) == counted


def test_the_default_order_named_is_the_same_answer(
    ledger: tuple[TestClient, dict[str, str]],
) -> None:
    client, paths = ledger
    params = {"account": paths["big"], "limit": 50, "offset": 30}
    plain = client.get("/transactions", params=params)
    named = client.get("/transactions", params={**params, "sort": "date", "direction": "desc"})
    assert plain.content == named.content


def test_payees_sort_as_a_person_reads_them(admin_client: TestClient) -> None:
    """Case and accents aside; a row with no payee last both ways."""
    _account(admin_client)
    for name in ("banana Stand", "Éclair House", "Apple Barn", None, "eclair annex", "Zoo"):
        _spend(admin_client, "-5.00", payee=name)
    ascending = ["Apple Barn", "banana Stand", "eclair annex", "Éclair House", "Zoo"]
    read = {
        direction: [r["payee"] for r in _all(admin_client, sort="payee", direction=direction)]
        for direction in DIRECTIONS
    }
    assert read == {"asc": [*ascending, None], "desc": [*ascending[::-1], None]}


def test_a_renamed_category_sorts_under_its_new_name(admin_client: TestClient) -> None:
    """The column shows the category's name; a rename never changes its path.
    Case and accents aside; two categories of one name stay apart by path."""
    _account(admin_client)
    ids = {}
    for name, path in (
        ("Auto", "expenses.auto"),
        ("Fuel", "expenses.auto.fuel"),
        ("books", "expenses.books"),
        ("Dining", "expenses.dining"),
        ("Épicerie", "expenses.epicerie"),
        ("Fuel", "expenses.heating"),
    ):
        body = {"name": name, "type": "category_expense", "path": path}
        response = admin_client.post("/categories", json=body)
        assert response.status_code == 201, response.text
        ids[path] = response.json()["id"]
    # Entered so that newest first is no sorted order, the two Fuels in turn.
    for leaf in ("heating", "dining", "auto.fuel", "epicerie", "auto", "heating", "books"):
        _spend(admin_client, "-5.00", category=f"expenses.{leaf}")

    def read() -> dict[str, list[str]]:
        return {
            direction: [
                row["category_path"].removeprefix("expenses.")
                for row in _all(admin_client, sort="category", direction=direction)
            ]
            for direction in DIRECTIONS
        }

    ascending = ["auto", "books", "dining", "epicerie", "auto.fuel", "heating", "heating"]
    assert read() == {"asc": ascending, "desc": ascending[::-1]}
    renamed = admin_client.patch(
        f"/categories/{ids['expenses.dining']}", json={"name": "Aardvark food"}
    )
    assert renamed.status_code == 200, renamed.text
    ascending = ["dining", "auto", "books", "epicerie", "auto.fuel", "heating", "heating"]
    assert read() == {"asc": ascending, "desc": ascending[::-1]}


def test_a_transfer_with_no_account_sorts_as_money_out(admin_client: TestClient) -> None:
    """With no account named every app lists a transfer as money out, so it
    sorts below the deposits; each account's register keeps its own side."""
    _account(admin_client)
    savings, loan = "assets.sorted_savings", "liabilities.sorted_loan"
    for name, type_, path in (("Savings", "savings", savings), ("Loan", "loan", loan)):
        body = {"name": name, "type": type_, "path": path}
        assert admin_client.post("/accounts", json=body).status_code == 201
    for amount in ("-500.00", "-30.00", "20.00", "450.00"):
        _spend(admin_client, amount)
    for to, amount in ((savings, "400.00"), (loan, "100.00")):
        response = admin_client.post(
            "/transactions/transfer",
            json={
                "from_account": ACCOUNT,
                "to_account": to,
                "amount": amount,
                "date": today().isoformat(),
                "status": "posted",
            },
        )
        assert response.status_code == 201, response.text

    ascending = ["-500.00", "-400.00", "-100.00", "-30.00", "20.00", "450.00"]
    for scope, expected in (({}, ascending), ({"account": ACCOUNT}, ascending)):
        for direction, order in (("asc", expected), ("desc", expected[::-1])):
            rows = _all(admin_client, sort="amount", direction=direction, **scope)
            shown = [r["shown"] for r in rows]
            assert shown == [Decimal(amount) for amount in order], (scope, direction)
    (received,) = _all(admin_client, account=savings, sort="amount")
    assert Decimal(received["amount"]) == Decimal("400.00")


def _post(shapes: dict[str, list[tuple[str, str]]]) -> None:
    """A row for each shape of postings, named by its bank text, newest first."""
    with db.get_sessionmaker().begin() as session:
        accounts = {a.path: a.id for a in session.scalars(select(Account))}
        for age, (name, legs) in enumerate(shapes.items()):
            row = Transaction(
                date=today() - timedelta(days=age),
                status="posted",
                origin="human",
                description=name,
            )
            row.postings = [
                Posting(account_id=accounts[path], amount=Decimal(amount), currency="USD")
                for path, amount in legs
            ]
            session.add(row)


def test_a_split_loan_payment_sorts_with_no_category(admin_client: TestClient) -> None:
    """It is a transfer: clients show the other account, not its interest
    category, so it comes last both ways. A row that merely has the same
    number of legs is no transfer and sorts under its category."""
    _account(admin_client)
    loan, interest = "liabilities.sorted_loan", "expenses.aa_interest"
    for path, body in (
        ("/accounts", {"name": "Loan", "type": "loan", "path": loan}),
        ("/categories", {"name": "Aa interest", "type": "category_expense", "path": interest}),
    ):
        assert admin_client.post(path, json=body).status_code == 201
    shapes = {
        "loan payment": [(ACCOUNT, "-612.40"), (loan, "540.15"), (interest, "72.25")],
        "not a transfer": [(ACCOUNT, "-500.00"), (loan, "540.00"), (interest, "-40.00")],
        "interest": [(ACCOUNT, "-5.00"), (interest, "5.00")],
        "food": [(ACCOUNT, "-6.00"), ("expenses.food", "6.00")],
    }
    _post(shapes)
    ascending = ["not a transfer", "interest", "food", "loan payment"]
    descending = ["food", "not a transfer", "interest", "loan payment"]
    for scope in ({}, {"account": ACCOUNT}):
        for direction, order in (("asc", ascending), ("desc", descending)):
            rows = _all(admin_client, sort="category", direction=direction, **scope)
            assert [row["description"] for row in rows] == order, (scope, direction)
    payment = rows[-1]
    assert payment["is_transfer"] and payment["category_path"] == interest


def test_a_row_on_a_system_account_sorts_with_no_category(admin_client: TestClient) -> None:
    """Purser's own entries show a label of their own ("Money put in", "Value
    change"), never the system account's name: last both ways, whichever
    system account. A reconciliation's adjustment on an ordinary account is
    on a category people see, so it sorts under that."""
    _account(admin_client)
    with db.get_sessionmaker().begin() as session:
        system = [
            account(session).path
            for account in (
                capital_account,
                opening_balances_account,
                revaluation_account,
                securities_account,
                split_clearing_account,
            )
        ]
    _post(
        {path: [(ACCOUNT, "-1.00"), (path, "1.00")] for path in system}
        # Two category lines, one of them a system account's: no one category.
        | {"mixed": [(ACCOUNT, "-3.00"), (system[0], "1.00"), ("expenses.food", "2.00")]}
        | {"food": [(ACCOUNT, "-6.00"), ("expenses.food", "6.00")]}
    )
    accounts = admin_client.get("/accounts").json()
    checking = next(a["id"] for a in accounts if a["path"] == ACCOUNT)
    reconciled = admin_client.post(
        f"/accounts/{checking}/reconcile",
        json={"as_of": today().isoformat(), "statement_balance": "12.00"},
    )
    assert reconciled.status_code in (200, 201), reconciled.text

    adjustment = "expenses.reconciliation_adjustments"
    for scope in ({}, {"account": ACCOUNT}):
        for direction, shown in (
            ("asc", ["expenses.food", adjustment]),
            ("desc", [adjustment, "expenses.food"]),
        ):
            rows = _all(admin_client, sort="category", direction=direction, **scope)
            assert [row["category_path"] for row in rows] == [*shown, *system, None]


def test_an_unknown_sort_is_refused(admin_client: TestClient) -> None:
    for params in ({"sort": "balance"}, {"sort": "amount", "direction": "up"}):
        assert admin_client.get("/transactions", params=params).status_code == 422


def test_a_cursor_pages_the_default_order_only(ledger: tuple[TestClient, dict[str, str]]) -> None:
    """A cursor is a row's place in the default order (decision 449): any
    other order gives none and refuses one, date ascending included."""
    client, paths = ledger
    params = {"account": paths["big"], "limit": 20}
    first = _get(client, **params)
    cursor = first["next_cursor"]
    assert cursor and _get(client, **params, sort="date", direction="desc") == first
    following = _get(client, **params, sort="date", direction="desc", after=cursor)
    assert following["items"] == _get(client, **params, offset=20)["items"]
    for sort in SORTS:
        for direction in DIRECTIONS:
            if (sort, direction) == ("date", "desc"):
                continue
            order = {"sort": sort, "direction": direction}
            for counted in (True, False):
                page = _get(client, **params, **order, include_total=counted)
                assert page["has_more"] and page["next_cursor"] is None, order
            # Refused even where the filters select nothing.
            for scope in (params, {"q": "date:<1990-01-01"}):
                refused = client.get("/transactions", params={**scope, **order, "after": cursor})
                assert refused.status_code == 422, order
                assert "default order" in refused.json()["detail"]


def test_a_live_subscription_keeps_a_sorted_read_current(admin_client: TestClient) -> None:
    _account(admin_client)
    _spend(admin_client, "-5.00")
    query = {"account": ACCOUNT, "sort": "amount", "direction": "asc"}
    # A second app: the server's own notices, not this client's writes, drive it.
    with (
        TestClient(create_app()) as live,
        live.websocket_connect("/live", headers=_browser(admin_client)) as socket,
    ):
        _ready(socket)
        socket.send_json({"type": "subscribe", "id": "s", "path": "/transactions", "query": query})
        _until(socket, [Decimal("-5.00")])
        _spend(admin_client, "-9.00")
        _spend(admin_client, "-7.00")
        text = _until(socket, [Decimal("-9.00"), Decimal("-7.00"), Decimal("-5.00")])
        assert text.endswith(f',"body":{admin_client.get("/transactions", params=query).text}}}')


def _until(socket: Any, amounts: list[Decimal]) -> str:
    """The first frame of the subscription whose rows show ``amounts``."""
    for _ in range(20):
        text = str(socket.receive_text())
        frame = json.loads(text)
        if frame.get("id") == "s" and amounts == [
            Decimal(row["amount"]) for row in frame["body"]["items"]
        ]:
            return text
    raise AssertionError(f"no frame showed {amounts}")
