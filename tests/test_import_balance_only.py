"""Balance adjustments (issue #983, DESIGN decision 182): ONE category,
``expenses.reconciliation_adjustments``, holds the difference a reconcile
posts and the lines a file import's request names
balance-only (``balance_only_categories``, or an override's ``balance_only``):
a loan's first balance and its payoff, a reconcile plug. It is never spending
or income: every report leaves it out and shows it on its own line. Each line
stays a row on its date, so every account's balance is what the file says,
and content hashes are untouched. Every target a request names is checked
before any work (issue #984).

Everything here is synthetic: example accounts, example payees and amounts.
"""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select, text

from tests import quicken_investment_store as store
from tests.conftest import today
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_mcp import live_server as live_server

D = Decimal

ACCOUNT_MAP = {"Checking": "assets.checking", "Mortgage One": "liabilities.mortgage"}
MAPPED = {"Adjustment": "expenses.adjustment"}
BALANCE = "expenses.reconciliation_adjustments"

# A loan entered with its first balance as an adjustment, paid every year,
# and zeroed by an adjustment when it was paid off; a checking account with
# a reconcile plug and a paycheck.
QIF = (
    "!Account\nNMortgage One\nTOth L\n^\n!Type:Oth L\n"
    "D3/1'17\nT-500,000.00\nPLoan as first entered\nLAdjustment\n^\n"
    "D6/1'17\nT2,000.00\nPExample Loan Servicer\nL[Checking]\n^\n"
    "D9/1'23\nT498,000.00\nPPayoff\nLAdjustment\n^\n"
    "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
    "D1/5'17\nT10,000.00\nPExample Employer\nLSalary\n^\n"
    "D6/1'17\nT-2,000.00\nPExample Loan Servicer\nL[Mortgage One]\n^\n"
    "D7/31'17\nT-12.34\nPBalance Adjustment\nLAdjustment\n^\n"
    "D8/2'17\nT-45.00\nPExample Grocer\nLGroceries\n^\n"
)

# The same rows as a Quicken CSV export: one planner, one result.
CSV = (
    "Date,Payee,Amount,Category,Account\n"
    "2017-03-01,Loan as first entered,-500000.00,Adjustment,Mortgage One\n"
    "2017-06-01,Example Loan Servicer,2000.00,[Checking],Mortgage One\n"
    "2023-09-01,Payoff,498000.00,Adjustment,Mortgage One\n"
    "2017-01-05,Example Employer,10000.00,Salary,Checking\n"
    "2017-06-01,Example Loan Servicer,-2000.00,[Mortgage One],Checking\n"
    "2017-07-31,Balance Adjustment,-12.34,Adjustment,Checking\n"
    "2017-08-02,Example Grocer,-45.00,Groceries,Checking\n"
)


@pytest.fixture
def engine(migrated_engine: Engine) -> Engine:
    return migrated_engine


@pytest.fixture
def seeded(admin_client: TestClient) -> TestClient:
    for name, type_, path in [
        ("Checking", "checking", "assets.checking"),
        ("Mortgage One", "loan", "liabilities.mortgage"),
    ]:
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    return admin_client


def _body(content: str, **extra: Any) -> dict[str, Any]:
    return {"content": content, "account_map": ACCOUNT_MAP, **extra}


def _ok(resp: Any) -> dict[str, Any]:
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def _spending(client: TestClient, year: int, category: str | None = None) -> D:
    params: dict[str, Any] = {"start": f"{year}-01-01", "end": f"{year}-12-31"}
    if category is not None:
        params["category"] = category
    return D(_ok(client.get("/spending/summary", params=params))["grand_total"])


def _balance_on(engine: Engine, path: str, day: str) -> D:
    with engine.connect() as conn:
        return D(
            conn.execute(
                text(
                    "SELECT COALESCE(SUM(p.amount), 0) FROM postings p"
                    " JOIN transactions t ON t.id = p.transaction_id"
                    " JOIN accounts a ON a.id = p.account_id"
                    " WHERE a.path = CAST(:p AS ltree) AND t.status IN ('posted', 'pending')"
                    " AND t.date <= :d"
                ),
                {"p": path, "d": day},
            ).scalar_one()
        )


def _rows_on(engine: Engine, path: str) -> list[tuple[Any, ...]]:
    with engine.connect() as conn:
        return [
            tuple(r)
            for r in conn.execute(
                text(
                    "SELECT t.date, p.amount, t.status, t.origin FROM postings p"
                    " JOIN transactions t ON t.id = p.transaction_id"
                    " JOIN accounts a ON a.id = p.account_id"
                    " WHERE a.path = CAST(:p AS ltree) AND t.status <> 'void'"
                    " ORDER BY t.date, p.amount"
                ),
                {"p": path},
            )
        ]


def _hashes(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        return set(
            conn.execute(
                text("SELECT content_hash FROM transactions WHERE content_hash IS NOT NULL")
            ).scalars()
        )


def _count(engine: Engine, table: str) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one())


# ---------------------------------------------------------------------------
# The file's adjustments leave spending; balances stay the file's
# ---------------------------------------------------------------------------


def test_without_the_option_an_adjustment_is_a_year_of_spending(
    seeded: TestClient,
) -> None:
    """The defect: a loan's first balance booked as half a million of 2017
    spending, its payoff as negative spending in 2023."""
    _ok(seeded.post("/import/qif", json=_body(QIF, category_map=MAPPED)))
    assert _spending(seeded, 2017) == D("500057.34")
    assert _spending(seeded, 2023) == D("-498000.00")


@pytest.mark.parametrize("fmt", ["qif", "csv"])
def test_balance_only_categories_go_to_the_balance_category(
    seeded: TestClient, engine: Engine, fmt: str
) -> None:
    content = QIF if fmt == "qif" else CSV
    body = _body(content, balance_only_categories=["Adjustment"])
    preview = _ok(seeded.post(f"/import/{fmt}/preview", json=body))
    # Per account and year: what leaves spending, before anything is written.
    assert preview["balance_only"] == [
        {
            "file_account": "Checking",
            "year": 2017,
            "file_category": "Adjustment",
            "lines": 1,
            "amount": "-12.34",
            "already_imported": {"lines": 0, "amount": "0"},
        },
        {
            "file_account": "Mortgage One",
            "year": 2017,
            "file_category": "Adjustment",
            "lines": 1,
            "amount": "-500000.00",
            "already_imported": {"lines": 0, "amount": "0"},
        },
        {
            "file_account": "Mortgage One",
            "year": 2023,
            "file_category": "Adjustment",
            "lines": 1,
            "amount": "498000.00",
            "already_imported": {"lines": 0, "amount": "0"},
        },
    ]
    assert preview["balance_only_unused"] == []
    # The largest lines first, to decide which deserve fixing at the source.
    assert [(r["file_account"], r["amount"]) for r in preview["balance_only_largest"]] == [
        ("Mortgage One", "-500000.00"),
        ("Mortgage One", "498000.00"),
        ("Checking", "-12.34"),
    ]
    summary = {row["file_category"]: row for row in preview["category_summary"]}
    assert summary["Adjustment"]["after"] == {"lines": 0, "amount": "0"}
    assert summary["Adjustment"]["moved"] == [
        {"category": BALANCE, "lines": 3, "amount": "-2012.34"}
    ]

    result = _ok(seeded.post(f"/import/{fmt}", json=body))
    for key in ("balance_only", "balance_only_largest", "balance_only_pairs"):
        assert result[key] == preview[key], key
    assert result["per_account"] == {a["name"]: a["counts"] for a in preview["accounts"]}

    # No year's spending or income moves; the grocer and the salary stay.
    assert _spending(seeded, 2017) == D("45.00")
    assert _spending(seeded, 2023) == D("0")
    assert _spending(seeded, 2017, "income") == D("-10000.00")
    # ... and they are shown on their own line, never silently dropped.
    line = _ok(
        seeded.get("/spending/summary", params={"start": "2017-01-01", "end": "2017-12-31"})
    )["balance_adjustments"]
    assert line == {"category": BALANCE, "total": "500012.3400", "transaction_count": 2}
    # Every balance is the file's, on every date.
    assert _balance_on(engine, "liabilities.mortgage", "2017-03-01") == D("-500000.00")
    assert _balance_on(engine, "liabilities.mortgage", "2022-12-31") == D("-498000.00")
    assert _balance_on(engine, "liabilities.mortgage", "2023-09-01") == D("0")
    assert _balance_on(engine, "assets.checking", "2017-12-31") == D("7942.66")
    # Each line is a row of its own on its date, in the one category.
    assert _rows_on(engine, BALANCE) == [
        (date(2017, 3, 1), D("500000.0000"), "posted", "import"),
        (date(2017, 7, 31), D("12.3400"), "posted", "import"),
        (date(2023, 9, 1), D("-498000.0000"), "posted", "import"),
    ]
    # The register shows them under that category; an import's line is
    # history, never flagged for review.
    rows = _ok(seeded.get("/transactions", params={"account": "liabilities.mortgage"}))
    adjusted = [r for r in rows["items"] if r["category_path"] == BALANCE]
    assert len(adjusted) == 2 and not any(r["needs_review"] for r in adjusted)

    # A re-run writes nothing.
    before = _count(engine, "transactions")
    again = _ok(seeded.post(f"/import/{fmt}", json=body))
    assert again["imported"] == 0 and _count(engine, "transactions") == before
    assert all(row["lines"] == 0 for row in again["balance_only"])


def test_content_hashes_do_not_change(admin_client: TestClient, engine: Engine) -> None:
    """The same file with and without the option is one set of identities:
    the option decides what a line is booked against, never what it is."""
    from tests.conftest import ADMIN_SETUP, reset_db

    def run(extra: dict[str, Any]) -> set[str]:
        reset_db(engine)
        assert admin_client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
        for name, type_, path in [
            ("Checking", "checking", "assets.checking"),
            ("Mortgage One", "loan", "liabilities.mortgage"),
        ]:
            admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        _ok(admin_client.post("/import/qif", json=_body(QIF, **extra)))
        return _hashes(engine)

    assert run({}) == run({"balance_only_categories": ["Adjustment"]})


def test_an_earlier_import_is_not_rewritten(seeded: TestClient, engine: Engine) -> None:
    """Rows an earlier import booked under an expense category stay there:
    the preview counts them as already imported, the commit writes nothing."""
    _ok(seeded.post("/import/qif", json=_body(QIF, category_map=MAPPED)))
    before = _rows_on(engine, "expenses.adjustment")
    assert len(before) == 3
    body = _body(QIF, balance_only_categories=["Adjustment"])
    preview = _ok(seeded.post("/import/qif/preview", json=body))
    mortgage_2017 = next(
        r
        for r in preview["balance_only"]
        if (r["file_account"], r["year"]) == ("Mortgage One", 2017)
    )
    assert mortgage_2017["lines"] == 0
    assert mortgage_2017["already_imported"] == {"lines": 1, "amount": "-500000.00"}
    result = _ok(seeded.post("/import/qif", json=body))
    assert result["imported"] == 0
    assert _rows_on(engine, "expenses.adjustment") == before
    assert _rows_on(engine, BALANCE) == []


def test_payee_memory_never_learns_the_balance_category(seeded: TestClient, engine: Engine) -> None:
    """#1006: two adjustment lines under one payee (a loan's first balance
    and its payoff entered under the lender's name) must not make the
    balance-adjustments category that payee's memory: a later fee of the
    payee with no category, from a file or a bank feed, would be born
    there, outside spending, and never asked about. Nor is the category
    offered to the AI categorizer."""
    from purser import categorize
    from purser.db import get_sessionmaker
    from purser.feed.importer import UNCATEGORIZED_EXPENSE, category_for_new_row
    from purser.models import Account

    lender = (
        "!Account\nNMortgage One\nTOth L\n^\n!Type:Oth L\n"
        "D3/1'17\nT-500,000.00\nPExample Loan Servicer\nLAdjustment\n^\n"
        "D9/1'23\nT498,000.00\nPExample Loan Servicer\nLAdjustment\n^\n"
    )
    _ok(seeded.post("/import/qif", json=_body(lender, balance_only_categories=["Adjustment"])))
    # The fee is on the loan, where the adjustment lines are: memory is kept
    # per account and direction (#1134), so only there is the exclusion read.
    later = (
        "!Account\nNMortgage One\nTOth L\n^\n!Type:Oth L\n"
        "D10/5'23\nT-75.00\nPExample Loan Servicer\n^\n"
    )
    _ok(seeded.post("/import/qif", json=_body(later)))
    with engine.connect() as conn:
        where = conn.execute(
            text(
                "SELECT a.path::text FROM postings p JOIN accounts a ON a.id = p.account_id"
                " JOIN transactions t ON t.id = p.transaction_id"
                " WHERE a.is_virtual AND p.amount = 75.00"
            )
        ).scalar_one()
    assert where == UNCATEGORIZED_EXPENSE
    with get_sessionmaker()() as session:
        # Asked on the loan, for money going out: where the adjustment lines
        # are (#1134 keys memory by account and direction).
        mortgage = session.execute(
            select(Account).where(Account.path == "liabilities.mortgage")
        ).scalar_one()
        category, from_memory = category_for_new_row(
            session, payee_name="Example Loan Servicer", account=mortgage, income=False
        )
        assert (category.path, from_memory) == (UNCATEGORIZED_EXPENSE, False)
        offer = categorize._load_offer(session)
        assert BALANCE not in offer.paths


def test_a_balance_only_report_too_long_is_refused_before_anything_is_written(
    seeded: TestClient, engine: Engine
) -> None:
    """#1006: ``balance_only`` lists one row per file account, year and file
    category; a request that would list more than 20,000 is a worded 422 at
    preview and at commit, and the commit writes nothing."""
    from purser import qif_import

    names = [f"Adjustment {i}" for i in range(10_001)]
    rows = "".join(
        f"2017-03-01,Example,-1.00,{name},{account}\n"
        for name in names
        for account in ("Checking", "Mortgage One")
    )
    body = _body("Date,Payee,Amount,Category,Account\n" + rows, balance_only_categories=names)
    before = _count(engine, "transactions")
    for route in ("/import/csv/preview", "/import/csv"):
        resp = seeded.post(route, json=body)
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == (
            "this request books balance-only lines under 20,002 combinations of file account, "
            "year and file category; one import reports at most 20,000. Name fewer categories "
            "in balance_only_categories, or import the file in parts"
        )
    assert _count(engine, "transactions") == before
    assert qif_import.MAX_BALANCE_ONLY_ROWS == 20_000


def test_unused_names_are_reported(seeded: TestClient) -> None:
    body = _body(QIF, balance_only_categories=["Adjustment", "Adjustmnet"])
    preview = _ok(seeded.post("/import/qif/preview", json=body))
    assert preview["balance_only_unused"] == ["Adjustmnet"]


# ---------------------------------------------------------------------------
# Overrides, splits, the cleared flag
# ---------------------------------------------------------------------------

DUPLICATE_QIF = (
    "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
    "D2/1'24\nT1,500.00\nPExample Employer\nLSalary\n^\n"
    "D2/1'24\nT1,500.00\nPExample Employer Dup\nLSalary\n^\n"
    "D2/28'24\nT-1,500.00\nPReconcile\nLAdjustment\n^\n"
)


def test_an_override_sends_a_duplicate_after_its_plug(seeded: TestClient, engine: Engine) -> None:
    """A duplicate deposit the source cancelled with a reconcile plug: the
    override books it balance-only too, so the pair nets to zero outside
    income and spending, and the real paycheck stays income."""
    body = {
        "content": DUPLICATE_QIF,
        "account_map": {"Checking": "assets.checking"},
        "balance_only_categories": ["Adjustment"],
        "category_overrides": [
            {
                "payee": {"mode": "equals", "text": "Example Employer Dup"},
                "amount_exact": "1500.00",
                "balance_only": True,
                "note": "duplicate the reconcile plug cancels",
            }
        ],
    }
    preview = _ok(seeded.post("/import/qif/preview", json=body))
    assert preview["category_overrides"][0]["category"] == BALANCE
    assert preview["category_overrides"][0]["lines"] == 1
    assert [(r["file_category"], r["lines"], r["amount"]) for r in preview["balance_only"]] == [
        ("Adjustment", 1, "-1500.00"),
        ("Salary", 1, "1500.00"),
    ]
    result = _ok(seeded.post("/import/qif", json=body))
    assert result["balance_only"] == preview["balance_only"]
    assert _spending(seeded, 2024, "income") == D("-1500.00")
    assert _spending(seeded, 2024) == D("0")
    assert sum(amount for _, amount, _, _ in _rows_on(engine, BALANCE)) == 0
    assert _balance_on(engine, "assets.checking", "2024-12-31") == D("1500.00")
    # The override's decision is the person's, kept per row.
    with engine.connect() as conn:
        audited = conn.execute(
            text("SELECT count(*) FROM audit_log WHERE action = 'transaction.import_override'")
        ).scalar_one()
    assert audited == 1


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"category": "expenses.x", "balance_only": True}, "one of the two"),
        ({}, "one of the two"),
        ({"balance_only": True, "within_days": 2}, "within_days"),
        ({"category": "equity.opening_balances"}, "balance_only_categories"),
        ({"category": "equity.anything"}, "balance_only_categories"),
    ],
)
def test_override_targets_are_checked(
    seeded: TestClient, override: dict[str, Any], message: str
) -> None:
    entry = {"payee": {"mode": "contains", "text": "employer"}, **override}
    body = {
        "content": DUPLICATE_QIF,
        "account_map": {"Checking": "assets.checking"},
        "category_overrides": [entry],
    }
    for path in ("/import/qif/preview", "/import/qif"):
        resp = seeded.post(path, json=body)
        assert resp.status_code == 422, resp.text
        assert message in resp.text


SPLIT_QIF = (
    "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
    "D3/3'25\nT-100.00\nPExample Store\nL--Split--\n"
    "SGroceries\n$-80.00\nSAdjustment\n$-20.00\n^\n"
    "D3/4'25\nT-30.00\nPExample Store\nL--Split--\n"
    "SAdjustment\n$-10.00\nSAdjustment\n$-20.00\n^\n"
    "D3/5'25\nT-60.00\nPExample Store\nL--Split--\n"
    "SGroceries\n$-60.00\n^\n"
    "D3/6'25\nT-5.00\nPReconcile\nLAdjustment\n^\n"
)


def test_a_split_rows_adjustment_lines(seeded: TestClient, engine: Engine) -> None:
    """A split's balance-only lines are lines of the split on the balance
    category: the row stays one row, its other lines stay spending."""
    body = {
        "content": SPLIT_QIF,
        "account_map": {"Checking": "assets.checking"},
        "balance_only_categories": ["Adjustment"],
    }
    preview = _ok(seeded.post("/import/qif/preview", json=body))
    assert [(r["lines"], r["amount"]) for r in preview["balance_only"]] == [(4, "-55.00")]
    result = _ok(seeded.post("/import/qif", json=body))
    assert result["balance_only"] == preview["balance_only"]
    assert _spending(seeded, 2025) == D("140.00")
    assert sorted(amount for _, amount, _, _ in _rows_on(engine, BALANCE)) == [
        D("5.0000"),
        D("10.0000"),
        D("20.0000"),
        D("20.0000"),
    ]
    assert _balance_on(engine, "assets.checking", "2025-12-31") == D("-195.00")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM transactions")).scalar_one() == 4
    before = _count(engine, "transactions")
    _ok(seeded.post("/import/qif", json=body))
    assert _count(engine, "transactions") == before


# ---------------------------------------------------------------------------
# Every target is checked before any work (#984)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("category_map", "message"),
    [
        ({"Adjustment": "equity.opening_balances"}, "balance_only_categories"),
        ({"Adjustment": "equity.anything"}, "balance_only_categories"),
        ({"Adjustment": "assets.checking"}, "is an account"),
        ({"Adjustment": "[Checking]"}, "is an account"),
    ],
)
def test_a_category_map_target_is_refused_before_anything_is_written(
    seeded: TestClient, engine: Engine, category_map: dict[str, str], message: str
) -> None:
    fetches = _count(engine, "raw_fetches")
    resp = seeded.post("/import/qif", json=_body(QIF, category_map=category_map))
    assert resp.status_code == 422, resp.text
    assert message in resp.text and "category_map['Adjustment']" in resp.text
    assert _count(engine, "raw_fetches") == fetches
    assert _count(engine, "transactions") == 0


def test_a_name_in_both_lists_is_refused(seeded: TestClient) -> None:
    body = _body(
        QIF,
        category_map={"Adjustment": "expenses.adjustment"},
        balance_only_categories=["Adjustment"],
    )
    resp = seeded.post("/import/qif", json=body)
    assert resp.status_code == 422 and "both" in resp.text


# ---------------------------------------------------------------------------
# The Quicken for Mac data file: register rows and an investment account's
# cash, in one request
# ---------------------------------------------------------------------------


def _quicken_file(tmp_path: Path) -> tuple[Path, int]:
    """A checking account with a reconcile plug and a loan entered by an
    adjustment, and a brokerage account whose cash was plugged, all under
    Quicken's own Adjustment category."""
    y = today().year - 2
    file = store.InvestmentStore(tmp_path / "data")
    checking = file.add_account("Everyday Checking", "CHECKING")
    loan = file.add_account("Car Loan", "LOAN")
    brokerage = file.add_account("Example Brokerage", "BROKERAGENORMAL")
    adjustment = file.add_category("Adjustment", internal="Adjustment")
    groceries = file.add_category("Groceries", store.EXPENSE)
    file.add_cash(checking, date(y, 1, 2), "1000.00", opening=True)
    file.add_cash(checking, date(y, 2, 1), "-45.00", category=groceries, payee="Example Grocer")
    file.add_cash(checking, date(y, 2, 28), "-12.34", category=adjustment, payee="Reconcile")
    file.add_cash(loan, date(y, 3, 1), "-9000.00", category=adjustment, payee="Loan entered")
    file.add_cash(loan, date(y + 1, 5, 1), "9000.00", category=adjustment, payee="Paid off")
    file.add_cash(brokerage, date(y, 1, 3), "500.00", opening=True)
    file.add_cash(brokerage, date(y, 3, 31), "7.50", category=adjustment, payee="Cash plug")
    return file.close(), y


def _quicken(client: TestClient, url: str, path: Path, request: dict[str, Any]) -> Any:
    with path.open("rb") as handle:
        return client.post(
            url,
            files={"file": ("data", handle, "application/octet-stream")},
            data={"request": json.dumps(request)},
        )


QUICKEN_MAP: dict[str, Any] = {
    "Everyday Checking": {"create": {"type": "checking", "path": "assets.checking"}},
    "Car Loan": {"create": {"type": "loan", "path": "liabilities.car_loan"}},
    "Example Brokerage": {"create": {"type": "brokerage", "path": "assets.brokerage"}},
}


def test_the_data_file_and_its_investment_cash(
    admin_client: TestClient, engine: Engine, tmp_path: Path
) -> None:
    path, y = _quicken_file(tmp_path)
    request = {
        "account_map": QUICKEN_MAP,
        "investments": {},
        "balance_only_categories": ["Adjustment"],
    }
    preview = _ok(_quicken(admin_client, "/import/quicken/preview", path, request))
    rows = [
        (r["file_account"], r["year"], r["lines"], r["amount"]) for r in preview["balance_only"]
    ]
    assert rows == [
        ("Car Loan", y, 1, "-9000.00"),
        ("Car Loan", y + 1, 1, "9000.00"),
        ("Everyday Checking", y, 1, "-12.34"),
        ("Example Brokerage", y, 1, "7.50"),
    ]
    assert preview["balance_only_unused"] == []
    details = {c["name"]: c for c in preview["category_details"]}
    assert details["Adjustment"]["balance_only"] is True
    assert [t["path"] for t in details["Adjustment"]["resolves_to"]] == [BALANCE]

    result = _ok(_quicken(admin_client, "/import/quicken", path, request))
    assert result["balance_only"] == preview["balance_only"]
    assert _spending(admin_client, y) == D("45.00")
    assert _spending(admin_client, y + 1) == D("0")
    assert _spending(admin_client, y, "income") == D("0")
    # The reconciliation report balances: every balance is the file's.
    assert {e["file_account"]: e["status"] for e in result["reconciliation"]} == {
        "Everyday Checking": "matches",
        "Car Loan": "matches",
    }
    assert _balance_on(engine, "assets.brokerage", f"{y}-12-31") == D("507.50")
    assert sorted(a for _, a, _, _ in _rows_on(engine, BALANCE)) == [
        D("-9000.0000"),
        D("-7.5000"),
        D("12.3400"),
        D("9000.0000"),
    ]
    before = _count(engine, "transactions")
    again = _ok(_quicken(admin_client, "/import/quicken", path, request))
    assert _count(engine, "transactions") == before
    assert all(r["lines"] == 0 for r in again["balance_only"])


def test_the_data_file_preview_names_a_category_map_target_the_commit_refuses(
    admin_client: TestClient, engine: Engine, tmp_path: Path
) -> None:
    """#984: the preview reports the refusal on the category; the commit
    refuses before it plans or writes anything."""
    path, _y = _quicken_file(tmp_path)
    request = {
        "account_map": QUICKEN_MAP,
        "investments": {},
        "category_map": {"Adjustment": "equity.opening_balances"},
    }
    preview = _ok(_quicken(admin_client, "/import/quicken/preview", path, request))
    details = {c["name"]: c for c in preview["category_details"]}
    assert "balance_only_categories" in details["Adjustment"]["error"]
    assert preview["investments"]["category_errors"]
    fetches = _count(engine, "raw_fetches")
    resp = _quicken(admin_client, "/import/quicken", path, request)
    assert resp.status_code == 422, resp.text
    assert "category_map['Adjustment']" in resp.text
    assert _count(engine, "transactions") == 0
    assert _count(engine, "raw_fetches") == fetches  # append-only: counted from here
    accounts = {a["path"] for a in admin_client.get("/accounts").json()}
    assert "assets.checking" not in accounts


# ---------------------------------------------------------------------------
# One category, never spending, on every surface (decision 182)
# ---------------------------------------------------------------------------


def _balance_rows(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return [
            str(r)
            for r in conn.execute(
                text(
                    "SELECT t.id FROM transactions t JOIN postings p ON p.transaction_id = t.id"
                    " JOIN accounts a ON a.id = p.account_id"
                    " WHERE a.path = CAST(:p AS ltree) AND t.status <> 'void'"
                    " AND NOT EXISTS (SELECT 1 FROM transactions r WHERE r.reverses_id = t.id)"
                    " ORDER BY t.date"
                ),
                {"p": BALANCE},
            ).scalars()
        ]


def test_retiring_the_import_takes_its_balance_rows(seeded: TestClient, engine: Engine) -> None:
    from purser.admin import retired_rows
    from purser.db import get_sessionmaker
    from purser.models import Transaction

    body = _body(QIF, balance_only_categories=["Adjustment"])
    _ok(seeded.post("/import/qif", json=body))
    with get_sessionmaker()() as session:
        batch = session.execute(
            text(
                "SELECT DISTINCT created_at FROM transactions"
                " WHERE origin = 'import' AND source_fetch_id IS NULL"
            )
        ).scalar_one()
        plan = retired_rows.plan_purge(session, None, [batch], row_ids=[])
        assert plan.refusal(unlink=False) is None, plan.blocked
        retired_rows.execute_purge(
            session, None, [batch], row_ids=[], unlink=False, actor_token_id=None
        )
        session.commit()
        assert session.query(Transaction).count() == 0
    assert _balance_rows(engine) == []
    # And imported again, the same rows come back.
    _ok(seeded.post("/import/qif", json=body))
    assert len(_balance_rows(engine)) == 3


def _reconciled(client: TestClient) -> None:
    """Checking reconciled to a statement 12.34 below its ledger balance:
    Purser's own adjustment, in the same category as an import's lines."""
    resp = client.post(
        "/categories",
        json={"name": "Groceries", "type": "category_expense", "path": "expenses.groceries"},
    )
    assert resp.status_code == 201, resp.text
    resp = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.groceries",
            "amount": "-100.00",
            "date": "2024-03-02",
            "status": "posted",
        },
    )
    assert resp.status_code == 201, resp.text
    checking = next(a for a in client.get("/accounts").json() if a["path"] == "assets.checking")
    resp = client.post(
        f"/accounts/{checking['id']}/reconcile",
        json={"as_of": "2024-03-31", "statement_balance": "-112.34"},
    )
    assert resp.status_code == 200, resp.text


def test_a_reconcile_adjustment_is_not_spending_and_still_needs_review(
    seeded: TestClient,
) -> None:
    _reconciled(seeded)
    summary = _ok(
        seeded.get("/spending/summary", params={"start": "2024-01-01", "end": "2024-12-31"})
    )
    assert D(summary["grand_total"]) == D("100.00")
    assert [g["key"] for g in summary["groups"]] == ["expenses.groceries"]
    assert summary["balance_adjustments"] == {
        "category": BALANCE,
        "total": "12.3400",
        "transaction_count": 1,
    }
    # Asked for itself, the category is the report.
    alone = _ok(
        seeded.get(
            "/spending/summary",
            params={"start": "2024-01-01", "end": "2024-12-31", "category": BALANCE},
        )
    )
    assert D(alone["grand_total"]) == D("12.34") and alone["balance_adjustments"] is None
    # The review rule is unchanged: Purser's own adjustment needs review.
    review = _ok(seeded.get("/transactions/review-summary"))
    assert review["reconciliation_adjustments"] == 1


def test_rollups_leave_them_out_and_name_them(seeded: TestClient) -> None:
    _reconciled(seeded)
    window = {"start": "2024-01-01", "end": "2024-12-31"}
    expenses = _ok(seeded.get("/categories/expenses/rollup", params=window))
    assert D(expenses["total"]) == D("100.00")
    assert expenses["balance_adjustments"]["transaction_count"] == 1
    own = _ok(seeded.get(f"/categories/{BALANCE}/rollup", params=window))
    assert D(own["total"]) == D("12.34") and own["balance_adjustments"] is None
    by_month = _ok(seeded.get("/spending/summary", params={**window, "group_by": "month"}))
    assert [(g["key"], D(g["total"])) for g in by_month["groups"]] == [("2024-03", D("100.00"))]


def test_the_spending_baseline_leaves_them_out(seeded: TestClient) -> None:
    from purser import ledger
    from purser.db import get_sessionmaker

    _reconciled(seeded)
    with get_sessionmaker()() as session:
        result = ledger.spending_baseline(
            session, period="2024-03", baseline="avg_3mo", today=date(2024, 12, 31)
        )
    assert D(result["grand_total"]) == D("100.00")
    assert all(row["key"] != BALANCE for row in result["rows"])


def test_budgets_never_count_them(seeded: TestClient) -> None:
    _reconciled(seeded)
    created = seeded.post(
        "/budgets",
        json={
            "name": "Household",
            "starts_on": "2024-01-01",
            "lines": [
                {"category": "expenses.groceries", "amount": "300.00"},
            ],
        },
    )
    assert created.status_code == 201, created.text
    status = _ok(
        seeded.get(f"/budgets/{created.json()['id']}/status", params={"period": "2024-03"})
    )
    assert D(status["totals"]["expense"]["actual"]) == D("100.00")
    assert D(status["unbudgeted"]["total"]) == D("0")
    assert status["balance_adjustments"]["transaction_count"] == 1
    refused = seeded.post(
        "/budgets",
        json={"name": "Plugs", "lines": [{"category": BALANCE, "amount": "10.00"}]},
    )
    assert refused.status_code == 422 and "never spending" in refused.text


def test_the_read_model_view_leaves_them_out(seeded: TestClient, engine: Engine) -> None:
    _reconciled(seeded)
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT category_path, total FROM readmodel.v1_spending_by_category_month"
                " WHERE month = '2024-03'"
            )
        ).all()
    assert [(r.category_path, D(r.total)) for r in rows] == [("expenses.groceries", D("100.00"))]


def test_the_spending_tool_names_them_beside_the_total(
    seeded: TestClient, live_server: LiveServer
) -> None:
    _reconciled(seeded)
    token = seeded.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()["token"]
    (tool,) = _mcp_call(
        live_server.url,
        token,
        [("spending_summary", {"start": "2024-01-01", "end": "2024-12-31"})],
    )
    assert D(tool["grand_total"]) == D("100.00")
    assert tool["balance_adjustments"]["category"] == BALANCE
    assert tool["balance_adjustments"]["transactions"] == 1
    assert [row["key"] for row in tool["rows"]] == ["expenses.groceries"]


PAIRS_QIF = (
    "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
    "D3/1'24\nT-300.00\nPReconcile\nLAdjustment\n^\n"
    "D3/2'24\nT-20.00\nPExample Grocer\nLGroceries\n^\n"
    "!Account\nNMortgage One\nTOth L\n^\n!Type:Oth L\n"
    "D3/3'24\nT300.00\nPExample Lender\n^\n"
)


def test_the_preview_spots_an_adjustment_that_is_a_transfer(seeded: TestClient) -> None:
    """A plug on one account and a line without a category on another, equal
    and opposite, two days apart: listed as a pair to fix at the source."""
    body = _body(PAIRS_QIF, balance_only_categories=["Adjustment"])
    preview = _ok(seeded.post("/import/qif/preview", json=body))
    assert preview["balance_only_pairs"] == [
        {
            "days_apart": 2,
            "out": {
                "file_account": "Checking",
                "date": "2024-03-01",
                "amount": "-300.00",
                "file_category": "Adjustment",
            },
            "in": {
                "file_account": "Mortgage One",
                "date": "2024-03-03",
                "amount": "300.00",
                "file_category": None,
            },
        }
    ]
    result = _ok(seeded.post("/import/qif", json=body))
    assert result["balance_only_pairs"] == preview["balance_only_pairs"]


# ---------------------------------------------------------------------------
# Property: identities, idempotence, balances and spending
# ---------------------------------------------------------------------------

# One file row: (account, day of 2025, cents, file category or None, a second
# line (category, cents) making it a split, or None).
_Row = tuple[str, int, int, str | None, tuple[str | None, int] | None]
_cents = st.integers(min_value=-500_000, max_value=500_000).filter(lambda c: c != 0)
_category = st.sampled_from(["Adjustment", "Food", "Pay", None])
_rows = st.lists(
    st.tuples(
        st.sampled_from(["Checking", "Mortgage One"]),
        st.integers(min_value=1, max_value=28),
        _cents,
        _category,
        st.one_of(st.none(), st.tuples(_category, _cents)),
    ),
    min_size=1,
    max_size=12,
)


def _money(cents: int) -> str:
    return str(D(cents) / 100)


def _property_qif(rows: list[_Row]) -> str:
    out = []
    for account in ("Checking", "Mortgage One"):
        out.append(f"!Account\nN{account}\nTBank\n^\n!Type:Bank\n")
        for owner, day, cents, category, second in rows:
            if owner != account:
                continue
            if second is None:
                line = f"L{category}\n" if category else ""
                out.append(f"D3/{day}'25\nT{_money(cents)}\nPExample Payee {day}\n{line}^\n")
            else:
                other, other_cents = second
                total = cents + other_cents
                splits = "".join(
                    f"S{c or ''}\n${_money(a)}\n"
                    for c, a in ((category, cents), (other, other_cents))
                )
                out.append(
                    f"D3/{day}'25\nT{_money(total)}\nPExample Payee {day}\nL--Split--\n{splits}^\n"
                )
    return "".join(out)


@settings(max_examples=15, deadline=None)
@given(rows=_rows)
def test_any_file_keeps_its_identities_balances_and_spending(
    migrated_engine: Engine, rows: list[_Row]
) -> None:
    """Whatever the file: with the option the identities are those of an
    import without it, a second run creates nothing, every account's
    balance is the file's, and spending and income are the file's lines
    less the balance-only ones."""
    from purser import ledger as ls
    from purser import qif_import
    from purser.db import get_sessionmaker
    from tests.conftest import reset_db

    content = _property_qif(rows)
    files: dict[str, D] = {"assets.checking": D(0), "liabilities.mortgage": D(0)}
    path_of = {"Checking": "assets.checking", "Mortgage One": "liabilities.mortgage"}
    expected_categories = D(0)
    for owner, _day, cents, category, second in rows:
        lines = [(category, cents)] if second is None else [(category, cents), second]
        total = sum(c for _, c in lines)
        if total == 0 and second is not None:
            continue  # a split netting to zero is a $0 marker row: never imported
        files[path_of[owner]] += D(total) / 100
        expected_categories += sum((D(c) / 100 for cat, c in lines if cat != "Adjustment"), D(0))

    def run(balance_only: list[str]) -> set[str]:
        reset_db(migrated_engine)
        with get_sessionmaker()() as s:
            ls.create_account(
                s, name="Checking", type_="checking", path="assets.checking", actor_token_id=None
            )
            ls.create_account(
                s,
                name="Mortgage One",
                type_="loan",
                path="liabilities.mortgage",
                actor_token_id=None,
            )
            s.commit()
            previewed = qif_import.preview(
                s, content, account_map=ACCOUNT_MAP, balance_only_categories=balance_only
            )
            result = qif_import.import_qif(
                s,
                content=content,
                account_map=ACCOUNT_MAP,
                balance_only_categories=balance_only,
                token=None,
            )
            s.commit()
            assert result["balance_only"] == previewed["balance_only"]
            assert result["per_account"] == {a["name"]: a["counts"] for a in previewed["accounts"]}
            again = qif_import.import_qif(
                s,
                content=content,
                account_map=ACCOUNT_MAP,
                balance_only_categories=balance_only,
                token=None,
            )
            s.commit()
            assert again["imported"] == 0 and again["promoted"] == 0
        return _hashes(migrated_engine)

    plain = run([])
    with_option = run(["Adjustment"])
    assert with_option == plain
    for path, total in files.items():
        assert _balance_on(migrated_engine, path, "2025-12-31") == total
    with migrated_engine.connect() as conn:
        categories = conn.execute(
            text(
                "SELECT COALESCE(SUM(p.amount), 0) FROM postings p"
                " JOIN accounts a ON a.id = p.account_id"
                " JOIN transactions t ON t.id = p.transaction_id"
                " WHERE a.type IN ('category_income', 'category_expense')"
                " AND NOT (a.path <@ 'expenses.reconciliation_adjustments')"
                " AND t.status IN ('posted', 'pending')"
            )
        ).scalar_one()
    # Category legs carry the negated line amounts.
    assert -D(categories) == expected_categories


def test_the_qif_preview_checks_and_counts_the_category_map(seeded: TestClient) -> None:
    """#984 on the QIF and CSV previews: a category_map target the commit
    refuses is refused by the preview too. One that names the balance-
    adjustments category itself is counted as the option is."""
    refused = seeded.post(
        "/import/qif/preview",
        json=_body(QIF, category_map={"Adjustment": "equity.opening_balances"}),
    )
    assert refused.status_code == 422 and "category_map['Adjustment']" in refused.text
    body = _body(QIF, category_map={"Adjustment": BALANCE})
    preview = _ok(seeded.post("/import/qif/preview", json=body))
    assert sum(r["lines"] for r in preview["balance_only"]) == 3
    result = _ok(seeded.post("/import/qif", json=body))
    assert result["balance_only"] == preview["balance_only"]
    assert _spending(seeded, 2017) == D("45.00")
