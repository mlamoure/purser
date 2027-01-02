"""``POST /transactions/selection/totals`` (#1590): the count and the total per
currency of the rows a person selected, by id or by the register's filter
minus some rows.

The reference is always ``GET /transactions`` itself: every total here is
compared with the sum of the rows that list returns for the same selection,
a void row left out (it moves nothing) and, with no account, a transfer signed
as the apps show it (``_shown``). Synthetic data only.
"""

import os
import statistics
import time
import uuid
from collections import defaultdict
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from purser import db, ledger
from purser.models import Account, Posting, Transaction
from purser.search import textcache
from tests.conftest import today
from tests.register_scale_seed import add_splits, seed

TOTALS = "/transactions/selection/totals"
CHECKING, SAVINGS, LOAN, EURO = (
    "assets.sel_checking",
    "assets.sel_savings",
    "liabilities.sel_loan",
    "assets.sel_euro",
)
FOOD, HOME, TRAVEL = "expenses.sel_food", "expenses.sel_home", "expenses.sel_travel"
EVERY_STATUS = ["pending", "posted", "expected", "void"]


def _ok(response: Any) -> Any:
    assert response.status_code < 300, response.text
    return response.json()


def _row(client: TestClient, account: str, category: str, amount: str, **over: Any) -> str:
    body = {
        "account": account,
        "category": category,
        "amount": amount,
        "date": today().isoformat(),
        "status": "posted",
        **over,
    }
    return str(_ok(client.post("/transactions", json=body))["id"])


@pytest.fixture
def rows(admin_client: TestClient) -> dict[str, str]:
    """One row of each shape a selection can hold, by name."""
    client = admin_client
    for name, type_, path, currency in (
        ("Checking", "checking", CHECKING, "USD"),
        ("Savings", "savings", SAVINGS, "USD"),
        ("Loan", "loan", LOAN, "USD"),
        ("Euro", "checking", EURO, "EUR"),
    ):
        body = {"name": name, "type": type_, "path": path, "currency": currency}
        _ok(client.post("/accounts", json=body))
    for name, path, currency in (
        ("Food", FOOD, "USD"),
        ("Home", HOME, "USD"),
        ("Travel", TRAVEL, "EUR"),
    ):
        body = {"name": name, "type": "category_expense", "path": path, "currency": currency}
        _ok(client.post("/categories", json=body))
    made = {
        "coffee": _row(client, CHECKING, FOOD, "-4.25", payee="Corner Coffee"),
        "refund": _row(client, CHECKING, FOOD, "12.10", payee="Corner Coffee"),
        "pending": _row(client, CHECKING, HOME, "-80.00", status="pending"),
        "expected": _row(client, CHECKING, HOME, "-33.33", status="expected"),
        "split": _row(client, CHECKING, FOOD, "-100.00", payee="Big Store"),
        "split_to_savings": _row(client, CHECKING, FOOD, "-60.00", payee="Big Store"),
        "voided": _row(client, CHECKING, FOOD, "-500.00"),
        "voided_pending": _row(client, CHECKING, FOOD, "-700.00", status="pending"),
        "euro": _row(client, EURO, TRAVEL, "-19.99"),
        "euro_pending": _row(client, EURO, TRAVEL, "-0.01", status="pending"),
    }
    transfer = {
        "from_account": CHECKING,
        "to_account": SAVINGS,
        "amount": "250.00",
        "date": today().isoformat(),
        "status": "posted",
    }
    made["transfer"] = _ok(client.post("/transactions/transfer", json=transfer))["id"]
    for name, second in (("split", HOME), ("split_to_savings", f"[{SAVINGS}]")):
        amount = Decimal("-100.00") if name == "split" else Decimal("-60.00")
        lines = [
            {"category": FOOD, "amount": "-10.00"},
            {"category": second, "amount": str(amount + 10)},
        ]
        _ok(client.put(f"/transactions/{made[name]}/split", json={"lines": lines}))
    for name in ("voided", "voided_pending"):
        _ok(client.post(f"/transactions/{made[name]}/void", json={}))
    return made


def _listed(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    """Every row GET /transactions answers for these filters, as shown."""
    out: list[dict[str, Any]] = []
    while True:
        page = _ok(client.get("/transactions", params={**params, "limit": 200, "offset": len(out)}))
        out += page["items"]
        if not page["has_more"]:
            return out if "account" in params else [_shown(row) for row in out]


def _shown(row: dict[str, Any]) -> dict[str, Any]:
    """A row of a list read without ``account``, with the amount the web app
    displays: ``acrossAccountsRow`` in ``frontend/src/lib/transfers.ts``, rule
    for rule. Change one and the other must follow."""
    moved = row["is_transfer"] and row["transfer_account_path"] and not row["split_account_path"]
    if moved and row["amount"] is not None and Decimal(row["amount"]) > 0:
        return {**row, "amount": str(-Decimal(row["amount"]))}
    return row


def _currency_of(client: TestClient) -> dict[str, str]:
    return {a["path"]: a["currency"] for a in _ok(client.get("/accounts"))}


def _summed(client: TestClient, listed: list[dict[str, Any]]) -> dict[str, Any]:
    """The answer the listed rows add up to, one by one."""
    currency = _currency_of(client)
    totals: dict[str, Decimal] = defaultdict(Decimal)
    without = 0
    for row in listed:
        if row["amount"] is None or row["void"] is not None or row["status"] == "void":
            without += 1
        else:
            totals[currency[row["account_path"]]] += Decimal(row["amount"])
    return {
        "count": len(listed),
        "totals": [{"currency": c, "total": t} for c, t in sorted(totals.items())],
        "without_amount": without,
    }


def _totals(client: TestClient, body: dict[str, Any], **params: Any) -> dict[str, Any]:
    answer = dict(_ok(client.post(TOTALS, params=params, json=body)))
    for line in answer["totals"]:
        assert isinstance(line["total"], str)  # money is a decimal string
        line["total"] = Decimal(line["total"])
    return answer


def _filters() -> list[dict[str, Any]]:
    return [
        {},
        {"status": EVERY_STATUS, "include_voided": True},
        {"status": ["posted"]},
        {"status": ["pending", "posted", "unmatched"]},
        {"status": ["expected"]},
        {"account": CHECKING},
        {"account": CHECKING, "status": EVERY_STATUS, "include_voided": True},
        {"account": SAVINGS},
        {"account": EURO},
        {"account": FOOD},
        {"category": FOOD},
        {"payee": "Corner Coffee"},
        {"q": "coffee"},
        {"q": "store -coffee"},
        {"q": "amount:>50"},
        {"q": "is:debit", "account": CHECKING},
        {"q": "status:posted", "status": ["pending"]},  # selects nothing
        {"needs_review": True},
        {"start": today().isoformat(), "end": today().isoformat()},
        {"exclude_account_types": ["checking"], "category": FOOD},
    ]


@pytest.mark.parametrize("cached", [False, True], ids=["cold search", "search cache"])
def test_a_filter_selection_is_the_sum_of_the_list(
    admin_client: TestClient, rows: dict[str, str], cached: bool
) -> None:
    if cached:
        textcache.warm()
    try:
        for params in _filters():
            listed = _listed(admin_client, **params)
            assert _totals(admin_client, {}, **params) == _summed(admin_client, listed), params
    finally:
        textcache.reset()


def test_the_figures_themselves(admin_client: TestClient, rows: dict[str, str]) -> None:
    """The arithmetic by hand, so the comparison above cannot be vacuous."""
    answer = _totals(admin_client, {}, status=EVERY_STATUS, include_voided=True)
    assert answer == {
        "count": 11,
        "totals": [
            {"currency": "EUR", "total": Decimal("-20.00")},
            # -4.25 + 12.10 - 80 - 33.33 - 100 - 60 (each split once, by the
            # row's amount) - 250 (a transfer seen from no account)
            {"currency": "USD", "total": Decimal("-515.48")},
        ],
        "without_amount": 2,  # the two voids
    }
    # From an account the transfer has that account's sign.
    checking = _totals(admin_client, {}, account=CHECKING, status=["posted"])
    assert checking["totals"] == [{"currency": "USD", "total": Decimal("-402.15")}]
    savings = _totals(admin_client, {}, account=SAVINGS)
    assert savings["totals"] == [{"currency": "USD", "total": Decimal("300.00")}]


def test_all_accounts_totals_what_the_page_shows(
    admin_client: TestClient, rows: dict[str, str]
) -> None:
    """A mixed selection under "All accounts" adds up to the amounts on the
    page, a transfer as money out. The page signs them with
    ``acrossAccountsRow`` in ``frontend/src/lib/transfers.ts``, which
    ``_shown`` repeats: change that rule and this one together."""
    client = admin_client
    picked = [rows[n] for n in ("coffee", "refund", "split_to_savings", "transfer")]
    shown = {row["id"]: Decimal(row["amount"]) for row in _listed(client) if row["id"] in picked}
    assert shown[rows["transfer"]] == Decimal("-250.00")
    total = Decimal("-302.15")  # -4.25 + 12.10 - 60 - 250
    assert sum(shown.values()) == total
    answer = _totals(client, {"transaction_ids": picked})
    assert answer["totals"] == [{"currency": "USD", "total": total}]
    # Select All less every other row of the view is the same selection.
    others = [row["id"] for row in _listed(client) if row["id"] not in picked]
    assert _totals(client, {"excluded_ids": others}) == answer
    # Both of the transfer's accounts keep their own side.
    for account, side in ((CHECKING, "-250.00"), (SAVINGS, "250.00")):
        one = _totals(client, {"transaction_ids": [rows["transfer"]]}, account=account)
        assert one["totals"] == [{"currency": "USD", "total": Decimal(side)}]


def test_a_list_of_ids(admin_client: TestClient, rows: dict[str, str]) -> None:
    client = admin_client
    everything = _listed(client, status=EVERY_STATUS, include_voided=True)
    by_id = {row["id"]: row for row in everything}
    picked = [rows[n] for n in ("coffee", "split", "voided", "expected", "transfer", "euro")]
    want = _summed(client, [by_id[i] for i in picked])
    assert want["count"] == 6 and want["without_amount"] == 1
    assert _totals(client, {"transaction_ids": picked}) == want
    # A row named twice counts once.
    assert _totals(client, {"transaction_ids": picked + picked[:2]}) == want
    # Seen from an account, by that account's amounts.
    register = {
        row["id"]: row
        for row in _listed(client, account=SAVINGS, status=EVERY_STATUS, include_voided=True)
    }
    sides = [rows["transfer"], rows["split_to_savings"]]
    assert _totals(client, {"transaction_ids": sides}, account=SAVINGS) == _summed(
        client, [register[i] for i in sides]
    )
    assert _totals(client, {"transaction_ids": []}) == {
        "count": 0,
        "totals": [],
        "without_amount": 0,
    }


def test_select_all_minus_some_rows(admin_client: TestClient, rows: dict[str, str]) -> None:
    client = admin_client
    out = [rows["coffee"], rows["split"], rows["euro"]]
    kept = [row for row in _listed(client) if row["id"] not in out]
    assert _totals(client, {"excluded_ids": out}) == _summed(client, kept)
    # A row the filter does not select, and one that is no longer there,
    # leave nothing out.
    answer = _totals(client, {"excluded_ids": [rows["euro"], str(uuid.uuid4())]}, account=CHECKING)
    assert answer == _totals(client, {}, account=CHECKING)
    everything = [row["id"] for row in _listed(client)]
    assert _totals(client, {"excluded_ids": everything})["count"] == 0


def test_an_id_follows_a_correction(admin_client: TestClient, rows: dict[str, str]) -> None:
    """The exact revision a client may still hold is its current row, once."""
    with db.get_sessionmaker()() as session:
        first = session.scalars(
            select(Transaction.id).where(Transaction.id == uuid.UUID(rows["split"]))
        ).one()
        revisions = session.scalars(
            select(Transaction.id).where(
                Transaction.stable_id == first, Transaction.is_reversal.is_(False)
            )
        ).all()
    assert len(revisions) > 1  # the split corrected the posted row
    answer = _totals(admin_client, {"transaction_ids": [str(i) for i in revisions]})
    assert answer["count"] == 1
    assert answer["totals"] == [{"currency": "USD", "total": Decimal("-100.00")}]


def _add_shapes() -> dict[str, str]:
    """A row for each shape of postings: ``{shape: public id}``."""
    shapes: dict[str, list[tuple[str, str]]] = {
        "loan payment": [(CHECKING, "-612.40"), (LOAN, "540.15"), (HOME, "72.25")],
        "remainder the wrong way": [(CHECKING, "-500.00"), (LOAN, "540.00"), (HOME, "-40.00")],
        "two real legs, one way": [(CHECKING, "-10.00"), (LOAN, "-5.00"), (HOME, "15.00")],
        "two categories": [(CHECKING, "-30.00"), (LOAN, "20.00"), (HOME, "6.00"), (FOOD, "4.00")],
        "three real legs": [(CHECKING, "-30.00"), (LOAN, "20.00"), (SAVINGS, "10.00")],
        "twice on one account": [(CHECKING, "-30.00"), (CHECKING, "30.00")],
        "zero transfer": [(CHECKING, "0.00"), (SAVINGS, "0.00")],
        "zero row": [(CHECKING, "0.00"), (HOME, "0.00")],
        "categories only": [(FOOD, "7.00"), (HOME, "-7.00")],
    }
    ids: dict[str, str] = {}
    with db.get_sessionmaker()() as session:
        accounts = {a.path: a.id for a in session.scalars(select(Account))}
        for name, legs in shapes.items():
            tx = Transaction(date=today(), status="posted", origin="human", description=name)
            tx.postings = [
                Posting(account_id=accounts[path], amount=Decimal(amount), currency="USD")
                for path, amount in legs
            ]
            session.add(tx)
            session.flush()
            session.refresh(tx)
            ids[name] = str(tx.stable_id)
        session.commit()
    return ids


def test_every_posting_shape_has_the_lists_amount(
    admin_client: TestClient, rows: dict[str, str]
) -> None:
    """SQL reads a row's amount as the list does for each shape of postings:
    a split loan payment is a transfer, a row that merely touches two real
    accounts has no flat amount (#245)."""
    client = admin_client
    ids = _add_shapes()
    seen: set[str] = set()
    for params in ({}, {"account": CHECKING}, {"account": LOAN}, {"account": SAVINGS}):
        listed = {row["id"]: row for row in _listed(client, **params)}
        for name, tx_id in ids.items():
            if tx_id not in listed:
                continue
            seen.add(name)
            answer = _totals(client, {"transaction_ids": [tx_id]}, **params)
            assert answer == _summed(client, [listed[tx_id]]), (name, params)
        assert _totals(client, {}, **params) == _summed(client, list(listed.values()))
    assert seen == set(ids)
    without = _totals(client, {"transaction_ids": list(ids.values())})["without_amount"]
    assert without == 7  # all but the loan payment and the zero row


@pytest.mark.parametrize("account", [None, CHECKING, LOAN, SAVINGS, HOME])
def test_an_amount_sort_orders_by_what_the_totals_add(
    admin_client: TestClient, rows: dict[str, str], account: str | None
) -> None:
    """``sort=amount`` (``tx_sort._amount``) and the totals (``_totals``) read
    a row's amount in SQL of their own. One rule: whatever is named, the
    sorted list runs by the total each row has alone, a row that has none
    last. A transfer is money out in both, or in neither."""
    client = admin_client
    _add_shapes()
    params = {} if account is None else {"account": account}
    for direction in ("asc", "desc"):
        # As the API gives them, in its order: _listed would sign them.
        page = _ok(
            client.get(
                "/transactions",
                params={**params, "sort": "amount", "direction": direction, "limit": 200},
            )
        )
        amounts = []
        for row in page["items"]:
            answer = _totals(client, {"transaction_ids": [row["id"]]}, **params)
            amounts.append(answer["totals"][0]["total"] if answer["totals"] else None)
        valued = [a for a in amounts if a is not None]
        assert valued == sorted(valued, reverse=direction == "desc"), direction
        assert amounts[len(valued) :] == [None] * (len(amounts) - len(valued))
        assert len(set(valued)) > 1


def test_what_is_refused(admin_client: TestClient, rows: dict[str, str]) -> None:
    client = admin_client
    missing = str(uuid.uuid4())
    response = client.post(TOTALS, json={"transaction_ids": [rows["coffee"], missing]})
    assert response.status_code == 404 and missing in response.text
    both = {"transaction_ids": [rows["coffee"]], "excluded_ids": [rows["split"]]}
    assert client.post(TOTALS, json=both).status_code == 422
    # A list of ids is the whole selection: a filter beside it says two things.
    ids = {"transaction_ids": [rows["coffee"]]}
    for params in ({"q": "coffee"}, {"status": "posted"}, {"exclude_account_types": "loan"}):
        assert client.post(TOTALS, params=params, json=ids).status_code == 422, params
    assert client.post(TOTALS, json={"ids": [rows["coffee"]]}).status_code == 422
    # The filter is refused exactly as the list refuses it.
    for params in ({"q": "amount:>x"}, {"account": "assets.nowhere"}, {"start": "yesterday"}):
        listed = client.get("/transactions", params=params)
        refused = client.post(TOTALS, params=params, json={})
        assert listed.status_code >= 400
        assert (refused.status_code, refused.json()) == (listed.status_code, listed.json())


def test_it_takes_every_filter_of_the_list(admin_client: TestClient) -> None:
    """A filter added to GET /transactions is one here too; only paging, the
    order, the date-order section, and what a listed row carries are the
    list's own. All activity totals cover both sections."""
    paths = admin_client.get("/openapi.json").json()["paths"]
    listed = {p["name"] for p in paths["/transactions"]["get"]["parameters"]}
    totals = {p["name"] for p in paths[TOTALS]["post"]["parameters"]}
    page_only = {
        "limit",
        "offset",
        "after",
        "include_total",
        "sort",
        "direction",
        "register_section",
        "with_category_provenance",
        "withhold",
    }
    assert listed - totals == page_only
    assert totals <= listed


def test_a_read_token_may_ask_and_it_is_audited_as_a_read(
    admin_client: TestClient, rows: dict[str, str]
) -> None:
    body = {"name": "reader", "actor": "agent", "scope": "read"}
    token = _ok(admin_client.post("/tokens", json=body))["token"]
    headers = {"Authorization": f"Bearer {token}"}
    answer = admin_client.post(TOTALS, json={}, headers=headers)
    assert answer.status_code == 200, answer.text
    from purser.models import AuditLog

    with db.get_sessionmaker()() as session:
        entry = session.scalars(
            select(AuditLog).where(AuditLog.action.like(f"%{TOTALS}")).order_by(AuditLog.at.desc())
        ).first()
        assert entry is not None and entry.kind == "read"


def test_no_row_is_loaded_into_python(admin_client: TestClient) -> None:
    """The same few statements and result rows for any size of selection, and
    the answer the list adds up to, on the scale seed's shapes in small:
    corrected rows, linked and open transfers, hand entries and splits."""
    with db.get_sessionmaker()() as session:
        seeded = seed(session, big=600, mid=200, others=2, small=40, fetches_per_day=1)
        big, mid, line = str(seeded.big.id), str(seeded.mid.id), seeded.others[0].path
    add_splits(admin_client, seeded.big, account_line=line)
    fetched: list[int] = []
    # The engine the app reads through now: a test that ran earlier in this
    # process may have replaced the one the session's fixture made.
    engine = db.get_engine()

    def count(conn: Any, cursor: Any, *_: Any) -> None:
        fetched.append(cursor.rowcount)

    for params in (
        {"account": big},
        {"account": mid},
        {"account": big, "status": EVERY_STATUS, "include_voided": True},
        {"account": big, "status": ["pending", "posted", "unmatched"]},
        {},
    ):
        listed = _listed(admin_client, **params)
        event.listen(engine, "after_cursor_execute", count)
        try:
            fetched.clear()
            answer = _totals(admin_client, {}, **params)
        finally:
            event.remove(engine, "after_cursor_execute", count)
        assert answer == _summed(admin_client, listed), params
        if "unmatched" not in params.get("status", ()):
            assert fetched, f"the listener saw no statement for {params}"
            assert max(fetched) < 10, (params, fetched)


@pytest.mark.timeout(3600)
@pytest.mark.skipif(not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="opt-in measurement")
def test_totals_of_a_fifty_thousand_row_selection(admin_client: TestClient) -> None:
    """RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_selection_totals.py -s -k fifty

    Timed through the HTTP app; median of five after one warm-up. Evidence,
    not a wall-clock threshold."""
    with db.get_sessionmaker()() as session:
        # The archived fetches play no part here: one a day seeds faster.
        seeded = seed(session, fetches_per_day=1)
        big, line = str(seeded.big.id), seeded.others[0].path
    add_splits(admin_client, seeded.big, every=80, account_line=line)
    textcache.warm()
    with db.get_sessionmaker()() as session:
        # The register's ids at once, not 250 pages of them.
        heads, _ = ledger.search_transactions(session, account_ref=big, limit=100_000)
        listed = [str(tx.stable_id) for tx in heads]
    cases: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
        "account, Select All": ({}, {"account": big}),
        "account, minus 1,000 rows": ({"excluded_ids": listed[:1000]}, {"account": big}),
        "account, default view": (
            {},
            {"account": big, "status": ["pending", "posted", "unmatched"]},
        ),
        "account, q=merchant (cache)": ({}, {"account": big, "q": "merchant"}),
        "every account": ({}, {}),
        "50 ids": ({"transaction_ids": listed[:50]}, {"account": big}),
        "5,000 ids": ({"transaction_ids": listed[:5000]}, {"account": big}),
        "every row's id": ({"transaction_ids": listed}, {"account": big}),
    }
    print(f"\n{seeded.rows} transaction rows, {len(listed)} in the account's register")
    try:
        for name, (body, params) in cases.items():
            _totals(admin_client, body, **params)
            timings = []
            for _ in range(5):
                began = time.perf_counter()
                answer = _totals(admin_client, body, **params)
                timings.append((time.perf_counter() - began) * 1000)
            print(f"{name:32} {answer['count']:7} rows {statistics.median(timings):8.0f} ms")
    finally:
        textcache.reset()
