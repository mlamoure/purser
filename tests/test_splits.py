# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Editable split transactions — category and [Account] lines, the Quicken
model (issue #590, DESIGN §3.3, decision 118).

A split is the row being split (its real leg keeps the bank's exact amount)
plus two or more lines, each a category or another real account; the lines
sum to the row's amount. An [Account] line's leg may be backed by that
account's own bank rows, merged in with lineage so nothing counts twice. A
split carries the split marker and is never a transfer. Un-split restores the
row and every backing row exactly.

Synthetic data only; fixed dates unless a test needs "recent".
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

import purser.db
from tests.conftest import today
from tests.revision_rows import live_revision_id
from tests.test_matching import _imported
from tests.test_mcp import (
    LiveServer,
    _mcp_call,
    live_server,  # noqa: F401 (fixture re-export)
)

D = Decimal
ON = date(2026, 7, 15)
CHECKING, SAVINGS, RETIREMENT, LOAN = (
    "assets.checking",
    "assets.savings",
    "assets.retirement",
    "liabilities.carloan",
)
SALARY, TAXES, GROCERIES, HOUSEHOLD, INTEREST = (
    "income.salary",
    "expenses.taxes",
    "expenses.groceries",
    "expenses.household",
    "expenses.interest",
)
PAYCHECK_LINES = [
    {"category": SALARY, "amount": "4000.00"},
    {"category": TAXES, "amount": "-900.00", "memo": "withholding"},
    {"category": f"[{RETIREMENT}]", "amount": "-600.00"},
]


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    for name, type_, path in (
        ("Everyday", "checking", CHECKING),
        ("Reserve", "savings", SAVINGS),
        ("Example 401(k)", "brokerage", RETIREMENT),
        ("Car Loan", "loan", LOAN),
    ):
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    for name, type_, path in (
        ("Salary", "category_income", SALARY),
        ("Taxes", "category_expense", TAXES),
        ("Groceries", "category_expense", GROCERIES),
        ("Household", "category_expense", HOUSEHOLD),
        ("Interest", "category_expense", INTEREST),
    ):
        resp = admin_client.post("/categories", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text


def _split(client: TestClient, tx_id: str, lines: list[dict[str, Any]], **kw: Any) -> Any:
    return client.put(f"/transactions/{tx_id}/split", json={"lines": lines, **kw})


def _ok(resp: Any) -> dict[str, Any]:
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def _balances(client: TestClient) -> dict[str, Decimal]:
    accounts = client.get("/accounts", params={"include_balances": True}).json()
    return {a["path"]: D(a["balance"]) for a in accounts if a.get("balance") is not None}


def _row(engine: Engine, tx_id: str) -> dict[str, Any]:
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT status, superseded_by, content_hash, split_account_id, origin, "
                "reverses_id FROM transactions WHERE id = :id"
            ),
            {"id": tx_id},
        ).one()
    return dict(row._mapping)


def _postings(engine: Engine, tx_id: str) -> list[tuple[str, Decimal]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT a.path::text, p.amount FROM postings p JOIN accounts a "
                "ON a.id = p.account_id WHERE p.transaction_id = :id"
            ),
            {"id": tx_id},
        ).all()
    return sorted((path, D(amount)) for path, amount in rows)


def _paycheck(client: TestClient, engine: Engine, **kw: Any) -> str:
    return _imported(client, engine, CHECKING, "2500.00", ON, payee="EXAMPLE PAYROLL", **kw)


def _contribution(client: TestClient, engine: Engine, amount: str = "600.00", **kw: Any) -> str:
    return _imported(
        client, engine, RETIREMENT, amount, ON + timedelta(days=1), payee="CONTRIBUTION", **kw
    )


def _two_plan_lines(second_line: str) -> list[dict[str, Any]]:
    return [
        PAYCHECK_LINES[0],
        {**PAYCHECK_LINES[1], "amount": str(D("-900.00") - D(second_line))},
        PAYCHECK_LINES[2],
        {"category": f"[{RETIREMENT}]", "amount": second_line, "memo": "plan correction"},
    ]


def _head(tx_id: str) -> str:
    """The row a bank line stands on now (a merge corrects a posted row's
    category, #1042)."""
    from purser import lineage

    with purser.db.get_sessionmaker()() as session:
        found = lineage.current_rows(session, [uuid.UUID(tx_id)])
    return str(found[uuid.UUID(tx_id)])


def _unmerge_all(client: TestClient, head: str) -> None:
    """Undo every merge that settles a line of split ``head``."""
    detail = client.get(f"/transactions/{head}").json()
    for merge_id in {line.get("merge_id") for line in detail["split"]["lines"]} - {None}:
        assert client.delete(f"/merges/{merge_id}").status_code == 200


def _clearing(engine: Engine) -> Decimal:
    with engine.connect() as conn:
        total = conn.execute(
            text(
                "SELECT COALESCE(SUM(p.amount), 0) FROM postings p JOIN accounts a "
                "ON a.id = p.account_id JOIN transactions t ON t.id = p.transaction_id "
                "WHERE a.path = 'equity.split_clearing' AND t.status IN ('pending', 'posted')"
            )
        ).scalar()
    return D(total)


def core_quantize(value: Decimal) -> Decimal:
    from purser.core import ledger as core

    return core.quantize(value)


def _events(engine: Engine, type_: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(text("SELECT COUNT(*) FROM events WHERE type = :t"), {"t": type_}).scalar()
        )


def _audit(engine: Engine, action: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT COUNT(*) FROM audit_log WHERE action = :a"), {"a": action}
            ).scalar()
        )


class TestSplitPostedRow:
    def test_reversal_and_replacement_keep_the_bank_amount_and_identity(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        tx_id = _paycheck(client, migrated_engine, content_hash="h-paycheck")
        body = _ok(_split(client, tx_id, PAYCHECK_LINES))
        head = body["transaction_id"]
        assert head == tx_id and body["replaces_id"] == tx_id
        assert body["status"] == "posted"
        # The original stays posted, corrected, and keeps the feed identity.
        original = _row(migrated_engine, tx_id)
        assert original["status"] == "posted" and original["content_hash"] == "h-paycheck"
        revision = live_revision_id(head)
        replacement = _row(migrated_engine, revision)
        assert replacement["split_account_id"] is not None
        assert _postings(migrated_engine, revision) == sorted(
            [
                (CHECKING, D("2500.0000")),
                (SALARY, D("-4000.0000")),
                (TAXES, D("900.0000")),
                (RETIREMENT, D("600.0000")),
            ]
        )
        detail = client.get(f"/transactions/{head}").json()
        assert detail["is_transfer"] is False
        assert detail["category_path"] is None
        assert detail["split_lines"] == 3 and detail["split_account_path"] == CHECKING
        assert D(detail["amount"]) == D("2500.00")
        lines = detail["split"]["lines"]
        assert [(line["target"], D(line["amount"])) for line in lines] == [
            (SALARY, D("4000.00")),
            (TAXES, D("-900.00")),
            (f"[{RETIREMENT}]", D("-600.00")),
        ]
        assert lines[1]["memo"] == "withholding"
        assert lines[2]["kind"] == "account" and lines[2]["backing_ids"] == []
        balances = _balances(client)
        assert balances[CHECKING] == D("2500.00")
        assert balances[RETIREMENT] == D("600.00")  # Purser's own leg, unbacked
        assert _audit(migrated_engine, "transaction.split") == 1
        assert _events(migrated_engine, "transaction.split") == 1

    def test_seen_from_the_line_account_the_row_shows_that_leg(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        head = _ok(_split(client, _paycheck(client, migrated_engine), PAYCHECK_LINES))[
            "transaction_id"
        ]
        items = client.get("/transactions", params={"account": RETIREMENT}).json()["items"]
        (row,) = [i for i in items if i["id"] == head]
        assert D(row["amount"]) == D("600.00")
        assert row["split_account_path"] == CHECKING and row["is_transfer"] is False
        assert row["has_linked_originals"] is False

    @pytest.mark.parametrize(
        ("second_line", "net"),
        [("75.0012", "524.9988"), ("-75.00", "675.00"), ("600.00", "0"), ("650.00", "-50.00")],
    )
    def test_register_and_search_use_the_destination_net(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        live_server: LiveServer,
        second_line: str,
        net: str,
    ) -> None:
        head = _ok(
            _split(client, _paycheck(client, migrated_engine), _two_plan_lines(second_line))
        )["transaction_id"]
        account = {"account": RETIREMENT}
        (row,) = _ok(client.get("/transactions", params=account))["items"]
        assert row["id"] == head and row["account_path"] == RETIREMENT
        assert D(row["amount"]) == D(row["balance"]) == D(net)
        for q, matches in [
            (f"amount:{abs(D(net))}", True),
            ("amount:600", False),
            ("is:credit", D(net) > 0),
            ("is:debit", D(net) < 0),
        ]:
            page = _ok(client.get("/transactions", params={**account, "q": q}))
            assert page["total"] == int(matches)
            assert [i["id"] for i in page["items"]] == ([head] if matches else [])

        detail = _ok(client.get(f"/transactions/{head}"))
        assert D(detail["amount"]) == D("2500.00")
        assert [
            D(line["amount"]) for line in detail["split"]["lines"] if line["kind"] == "account"
        ] == [
            D("-600.00"),
            D(second_line),
        ]
        q = "account:retirement amount:2500 is:credit"
        (unscoped,) = _ok(client.get("/transactions", params={"q": q}))["items"]
        assert unscoped["id"] == head and D(unscoped["amount"]) == D("2500.00")

        token = client.post("/tokens", json={"name": "register reader", "scopes": ["read"]})
        assert token.status_code == 201, token.text
        (mcp_page,) = _mcp_call(
            live_server.url,
            token.json()["token"],
            [("search_transactions", {**account, "q": f"amount:{abs(D(net))}"})],
        )
        (mcp_row,) = mcp_page["items"]
        assert mcp_row["id"] == head and mcp_row["amount"] == row["amount"]

    def test_a_loan_payment_shaped_split_is_not_a_transfer(
        self, seeded: None, client: TestClient, migrated_engine: Engine, db_session: Session
    ) -> None:
        from purser import transfers
        from purser.core import ledger as core
        from purser.models import Transaction

        out_id = _imported(client, migrated_engine, CHECKING, "-612.40", ON, payee="LOAN")
        head = _ok(
            _split(
                client,
                out_id,
                [
                    {"category": f"[{LOAN}]", "amount": "-540.15"},
                    {"category": INTEREST, "amount": "-72.25"},
                ],
            )
        )["transaction_id"]
        tx = db_session.get(Transaction, uuid.UUID(live_revision_id(head)))
        assert tx is not None
        legs = [core.Leg(p.account_id, D(p.amount), p.account.is_virtual) for p in tx.postings]
        # Decision 62's exact shape — the marker alone keeps it a split.
        assert core.transfer_shape(legs) is core.TransferShape.SPLIT
        assert transfers.transfer_shape(tx) is None and not transfers.is_transfer(tx)
        assert client.get(f"/transactions/{head}").json()["is_transfer"] is False
        resp = client.post(f"/transactions/{head}/unlink-transfer")
        assert resp.status_code == 422
        with migrated_engine.connect() as conn:
            view = conn.execute(
                text(
                    "SELECT is_transfer, category_path, account_path, amount "
                    "FROM readmodel.v2_transactions_flat WHERE id = :id"
                ),
                {"id": live_revision_id(head)},
            ).one()
        assert view.is_transfer is False and view.category_path is None
        assert view.account_path == CHECKING and D(view.amount) == D("-612.40")

    def test_dry_run_writes_nothing(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        tx_id = _paycheck(client, migrated_engine)
        backer = _contribution(client, migrated_engine)
        lines = [*PAYCHECK_LINES[:2], {**PAYCHECK_LINES[2], "backing_ids": [backer]}]
        body = _ok(_split(client, tx_id, lines, dry_run=True))
        assert body["dry_run"] is True and body["backing_added"] == [backer]
        assert _row(migrated_engine, tx_id)["split_account_id"] is None
        assert _row(migrated_engine, backer)["status"] == "posted"
        assert _audit(migrated_engine, "transaction.split") == 0

    def test_write_scope_is_required(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        tx_id = _paycheck(client, migrated_engine)
        reader = client.post("/tokens", json={"name": "reader", "scopes": ["read"]})
        headers = {"Authorization": f"Bearer {reader.json()['token']}"}
        resp = client.put(
            f"/transactions/{tx_id}/split", json={"lines": PAYCHECK_LINES}, headers=headers
        )
        assert resp.status_code == 403
        resp = client.delete(f"/transactions/{tx_id}/split", headers=headers)
        assert resp.status_code == 403
        resp = client.get(
            f"/transactions/{tx_id}/split/candidates",
            params={"account": RETIREMENT},
            headers=headers,
        )
        assert resp.status_code == 200


class TestBacking:
    def test_register_net_only_counts_split_legs_still_on_the_account(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        head = _ok(_split(client, _paycheck(client, migrated_engine), _two_plan_lines("75.00")))[
            "transaction_id"
        ]
        contribution = _contribution(client, migrated_engine)
        _ok(
            client.post(
                "/merges",
                json={"entries": [{"transaction_id": head, "line": 3}], "row_ids": [contribution]},
            )
        )
        params = {"account": RETIREMENT, "q": "amount:75 is:debit"}
        (remaining,) = _ok(client.get("/transactions", params=params))["items"]
        assert remaining["id"] == head
        assert D(remaining["amount"]) == D("-75.00")
        (record,) = _ok(
            client.get("/transactions", params={"account": RETIREMENT, "q": "amount:600 is:credit"})
        )["items"]
        assert record["id"] == contribution
        assert D(record["amount"]) == D(record["merge"]["covers"][0]["amount"]) == D("600.00")

        refund = _contribution(client, migrated_engine, "-75.00")
        _ok(
            client.post(
                "/merges",
                json={"entries": [{"transaction_id": head, "line": 4}], "row_ids": [refund]},
            )
        )
        (recorded_refund,) = _ok(client.get("/transactions", params=params))["items"]
        assert recorded_refund["id"] == refund
        assert D(recorded_refund["amount"]) == D("-75.00")
        page = _ok(client.get("/transactions", params={"account": RETIREMENT}))
        assert {i["id"] for i in page["items"]} == {contribution, refund}
        assert _balances(client)[RETIREMENT] == D("525.00")

    def test_a_backed_line_counts_the_money_once(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """backing_ids is the merge's alias (#1042): the line and the row
        are merged, the row stays the record on its account."""
        tx_id = _paycheck(client, migrated_engine)
        backer = _contribution(client, migrated_engine, content_hash="h-401k")
        assert _balances(client)[RETIREMENT] == D("600.00")  # the row
        lines = [*PAYCHECK_LINES[:2], {**PAYCHECK_LINES[2], "backing_ids": [backer]}]
        head = _ok(_split(client, tx_id, lines))["transaction_id"]
        assert _balances(client)[RETIREMENT] == D("600.00")  # once
        record = _head(backer)
        assert record != backer and _row(migrated_engine, backer)["content_hash"] == "h-401k"
        assert ("equity.split_clearing", D("-600.00")) in _postings(migrated_engine, record)
        detail = client.get(f"/transactions/{head}").json()
        line = detail["split"]["lines"][2]
        assert line["backing_ids"] == [backer] and line["merge_kind"] == "feed_rows"
        assert line["target"] == f"[{RETIREMENT}]" and D(line["amount"]) == D("-600.00")
        assert detail["has_linked_originals"] is False
        assert _clearing(migrated_engine) == 0

    def test_several_pending_rows_back_one_line(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        tx_id = _paycheck(client, migrated_engine)
        funds = [
            _contribution(client, migrated_engine, a, status="pending", content_hash=f"h-fund-{a}")
            for a in ("250.00", "350.00")
        ]
        lines = [*PAYCHECK_LINES[:2], {**PAYCHECK_LINES[2], "backing_ids": funds}]
        head = _ok(_split(client, tx_id, lines))["transaction_id"]
        assert _balances(client)[RETIREMENT] == D("600.00")
        # A pending record is re-pointed in place: still pending, same id.
        assert all(_row(migrated_engine, f)["status"] == "pending" for f in funds)
        assert all(_head(f) == f for f in funds)
        # Un-split is refused while a merge settles a line (#1042 A8).
        refused = client.delete(f"/transactions/{head}/split")
        assert refused.status_code == 422 and "unmerge it first" in refused.json()["detail"]
        _unmerge_all(client, head)
        restored = sorted(
            (_row(migrated_engine, f)["status"], _row(migrated_engine, f)["content_hash"])
            for f in funds
        )
        assert restored == [("pending", "h-fund-250.00"), ("pending", "h-fund-350.00")]
        body = _ok(client.delete(f"/transactions/{_head(head)}/split"))
        assert body["restored_ids"] == []
        assert _balances(client)[RETIREMENT] == D("600.00")

    def test_candidates_list_exact_rows_near_the_date(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        tx_id = _paycheck(client, migrated_engine)
        exact = _contribution(client, migrated_engine)
        other = _contribution(client, migrated_engine, "75.00")
        _imported(client, migrated_engine, RETIREMENT, "600.00", ON + timedelta(days=30))
        found = client.get(
            f"/transactions/{tx_id}/split/candidates",
            params={"account": RETIREMENT, "amount": "600.00"},
        ).json()
        ids = [c["id"] for c in found["candidates"]]
        assert ids == [exact, other]  # nearest amount first; the far row is outside 7 days
        assert found["candidates"][0]["exact"] is True and found["window_days"] == 7

    @pytest.mark.parametrize(
        ("case", "message"),
        [
            ("wrong_account", "not on assets.retirement"),
            ("sum", "sum to"),
            ("twice", "back one line only"),
            ("category_line", "only an [Account] line is backed"),
            ("matched", "has a match with a scheduled transaction"),
            ("manual", "not a bank row"),
            ("split", "is a split"),
        ],
    )
    def test_refusals(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        case: str,
        message: str,
    ) -> None:
        tx_id = _paycheck(client, migrated_engine)
        backer = _contribution(client, migrated_engine)
        lines = [dict(line) for line in PAYCHECK_LINES]
        if case == "wrong_account":
            lines[2]["backing_ids"] = [
                _imported(client, migrated_engine, SAVINGS, "600.00", ON, payee="X")
            ]
        elif case == "sum":
            lines[2]["backing_ids"] = [_contribution(client, migrated_engine, "599.00")]
        elif case == "twice":
            lines = [
                {"category": SALARY, "amount": "4000.00"},
                {"category": TAXES, "amount": "-2300.00"},
                {"category": f"[{RETIREMENT}]", "amount": "-600.00", "backing_ids": [backer]},
                {"category": f"[{RETIREMENT}]", "amount": "-600.00", "backing_ids": [backer]},
                {"category": GROCERIES, "amount": "2000.00"},
            ]
        elif case == "category_line":
            lines[1]["backing_ids"] = [backer]
        elif case == "matched":
            expected = client.post(
                "/transactions",
                json={
                    "account": RETIREMENT,
                    "category": SALARY,
                    "amount": "600.00",
                    "date": (ON + timedelta(days=1)).isoformat(),
                    "payee": "CONTRIBUTION",
                    "status": "expected",
                },
            ).json()["id"]
            assert client.post(
                "/matching/match", json={"expected_id": expected, "posted_id": backer}
            ).status_code in (200, 201)
            lines[2]["backing_ids"] = [backer]
        elif case == "manual":
            manual = client.post(
                "/transactions",
                json={
                    "account": RETIREMENT,
                    "category": SALARY,
                    "amount": "600.00",
                    "date": ON.isoformat(),
                    "status": "posted",
                },
            ).json()["id"]
            lines[2]["backing_ids"] = [manual]
        elif case == "split":
            other = _imported(client, migrated_engine, RETIREMENT, "600.00", ON, payee="Y")
            other_head = _ok(
                _split(
                    client,
                    other,
                    [
                        {"category": SALARY, "amount": "500.00"},
                        {"category": GROCERIES, "amount": "100.00"},
                    ],
                )
            )["transaction_id"]
            lines[2]["backing_ids"] = [other_head]
        resp = _split(client, tx_id, lines)
        assert resp.status_code == 422, resp.text
        assert message in resp.json()["detail"]
        assert _row(migrated_engine, tx_id)["split_account_id"] is None


class TestRefusals:
    @pytest.mark.parametrize(
        ("lines", "message"),
        [
            (
                [{"category": SALARY, "amount": "2500.00"}, {"category": TAXES, "amount": "1"}],
                "sum",
            ),
            (
                [{"category": SALARY, "amount": "2500.00"}, {"category": TAXES, "amount": "0"}],
                "nonzero",
            ),
            (
                [
                    {"category": SALARY, "amount": "2000.00"},
                    {"category": f"[{CHECKING}]", "amount": "500.00"},
                ],
                "own account",
            ),
            (
                [
                    {"category": SALARY, "amount": "2000.00"},
                    {"category": f"[{TAXES}]", "amount": "500.00"},
                ],
                "write it without brackets",
            ),
            (
                [
                    {"category": SALARY, "amount": "2000.00"},
                    {"category": SAVINGS, "amount": "500.00"},
                ],
                "write it as [assets.savings]",
            ),
            (
                [
                    {"category": SALARY, "amount": "2000.00"},
                    {"category": "equity.securities", "amount": "500.00"},
                ],
                "",
            ),
        ],
    )
    def test_bad_lines(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        lines: list[dict[str, Any]],
        message: str,
    ) -> None:
        from purser import ledger as ledger_service

        with purser.db.get_sessionmaker()() as session:
            ledger_service.securities_account(session)
            session.commit()
        tx_id = _paycheck(client, migrated_engine)
        resp = _split(client, tx_id, lines)
        assert resp.status_code == 422, resp.text
        assert message in resp.json()["detail"]

    def test_one_line_is_refused_by_the_schema(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        tx_id = _paycheck(client, migrated_engine)
        assert _split(client, tx_id, [{"category": SALARY, "amount": "2500.00"}]).status_code == 422

    def test_rows_a_split_never_takes(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        expected = client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": SALARY,
                "amount": "2500.00",
                "date": (today() + timedelta(days=1)).isoformat(),
                "status": "expected",
            },
        ).json()["id"]
        resp = _split(client, expected, PAYCHECK_LINES)
        assert resp.status_code == 422 and "expected" in resp.json()["detail"]
        transfer = client.post(
            "/transactions/transfer",
            json={
                "from_account": SAVINGS,
                "to_account": CHECKING,
                "amount": "2500.00",
                "date": ON.isoformat(),
                "status": "posted",
            },
        ).json()["id"]
        resp = _split(client, transfer, PAYCHECK_LINES)
        assert resp.status_code == 422 and "transfer is not split" in resp.json()["detail"]
        posted = _paycheck(client, migrated_engine)
        _ok(_split(client, posted, PAYCHECK_LINES))
        resp = _split(client, posted, PAYCHECK_LINES)
        assert _ok(resp)["transaction_id"] == posted

    def test_posted_split_can_correct_a_closed_line(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        tx_id = _paycheck(client, migrated_engine)
        savings = next(a for a in client.get("/accounts").json() if a["path"] == SAVINGS)
        assert client.post(f"/accounts/{savings['id']}/close", json={}).status_code == 200
        resp = _split(
            client,
            tx_id,
            [
                {"category": SALARY, "amount": "2600.00"},
                {"category": f"[{SAVINGS}]", "amount": "-100"},
            ],
        )
        assert resp.status_code == 200, resp.text
        assert (
            _postings(migrated_engine, live_revision_id(resp.json()["transaction_id"])).count(
                (SAVINGS, D(100))
            )
            == 1
        )

    def test_a_flat_edit_of_a_split_points_at_the_split_path(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        head = _ok(_split(client, _paycheck(client, migrated_engine), PAYCHECK_LINES))[
            "transaction_id"
        ]
        resp = client.patch(f"/transactions/{head}", json={"category": GROCERIES})
        assert resp.status_code == 422 and "split_transaction" in resp.json()["detail"]

    def test_a_backed_manual_pending_split_is_never_voided_by_hand(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        manual = client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": SALARY,
                "amount": "2500.00",
                "date": ON.isoformat(),
                "status": "pending",
            },
        ).json()["id"]
        backer = _contribution(client, migrated_engine)
        lines = [*PAYCHECK_LINES[:2], {**PAYCHECK_LINES[2], "backing_ids": [backer]}]
        body = _ok(_split(client, manual, lines))
        assert body["transaction_id"] == manual and body["replaces_id"] is None  # in place
        resp = client.post(f"/transactions/{manual}/void")
        assert resp.status_code == 422 and "unmerge it first" in resp.json()["detail"]


class TestReplaceAndUnsplit:
    def test_a_merged_split_keeps_its_lines_until_unmerged(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """A lines-changing re-split of a split a merge settles is refused,
        naming Unmerge (#1042 A8); undone, the re-split takes the rows it
        names again."""
        tx_id = _paycheck(client, migrated_engine)
        keep = _contribution(client, migrated_engine, "400.00", content_hash="h-keep")
        drop = _contribution(client, migrated_engine, "200.00", content_hash="h-drop")
        lines = [*PAYCHECK_LINES[:2], {**PAYCHECK_LINES[2], "backing_ids": [keep, drop]}]
        first = _ok(_split(client, tx_id, lines))["transaction_id"]
        second_lines = [
            {"category": SALARY, "amount": "4000.00"},
            {"category": TAXES, "amount": "-1100.00"},
            {"category": f"[{RETIREMENT}]", "amount": "-400.00", "backing_ids": [_head(keep)]},
        ]
        refused = _split(client, first, second_lines)
        assert refused.status_code == 422 and "unmerge it first" in refused.json()["detail"]
        _unmerge_all(client, first)
        assert _balances(client)[RETIREMENT] == D("1200.00")  # the entry and both rows
        body = _ok(_split(client, _head(first), second_lines))
        second = body["transaction_id"]
        assert _balances(client)[RETIREMENT] == D("600.00")  # 400 settled + 200 on its own
        line = client.get(f"/transactions/{second}").json()["split"]["lines"][2]
        assert line["backing_ids"] == [keep]
        assert _row(migrated_engine, _head(drop))["status"] == "posted"

    def test_unsplit_restores_the_row_once_unmerged(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        tx_id = _paycheck(client, migrated_engine, content_hash="h-pay")
        before = _postings(migrated_engine, tx_id)
        backer = _contribution(client, migrated_engine, content_hash="h-401k")
        backer_before = _postings(migrated_engine, backer)
        lines = [*PAYCHECK_LINES[:2], {**PAYCHECK_LINES[2], "backing_ids": [backer]}]
        head = _ok(_split(client, tx_id, lines))["transaction_id"]
        _unmerge_all(client, head)
        # The record got its category back; the identity stayed on the original.
        assert _postings(migrated_engine, _head(backer)) == backer_before
        assert _row(migrated_engine, backer)["content_hash"] == "h-401k"
        body = _ok(
            client.delete(
                f"/transactions/{_head(head)}/split", params={"category": "expenses.uncategorized"}
            )
        )
        flat = body["transaction_id"]
        assert _postings(migrated_engine, flat) == before
        assert _row(migrated_engine, flat)["split_account_id"] is None
        assert body["restored_ids"] == []
        assert _balances(client)[RETIREMENT] == D("600.00")
        assert _audit(migrated_engine, "transaction.unsplit") == 1
        assert _events(migrated_engine, "transaction.unsplit") == 1
        assert _clearing(migrated_engine) == 0
        # The placeholder by sign when no category is given.
        head2 = _ok(_split(client, flat, PAYCHECK_LINES))["transaction_id"]
        flat2 = _ok(client.delete(f"/transactions/{head2}/split"))
        assert flat2["category"] == "income.uncategorized"

    def test_a_qif_split_is_editable_through_the_same_path(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser import ledger as ledger_service
        from purser.core import ledger as core

        with purser.db.get_sessionmaker()() as session:
            salary = ledger_service.resolve_account(session, SALARY)
            taxes = ledger_service.resolve_account(session, TAXES)
            qif = ledger_service.create_split_transaction(
                session,
                account_ref=CHECKING,
                amount=D("2500.00"),
                lines=[
                    core.SplitLine(salary.id, D("3400.00")),
                    core.SplitLine(taxes.id, D("-900")),
                ],
                date=ON,
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash="qif-hash",
            )
            session.commit()
            qif_id = str(qif.id)
        detail = client.get(f"/transactions/{qif_id}").json()
        assert detail["split_lines"] == 2 and detail["split"]["lines"][0]["target"] == SALARY
        head = _ok(_split(client, qif_id, PAYCHECK_LINES))["transaction_id"]
        assert client.get(f"/transactions/{head}").json()["split_lines"] == 3
        assert _row(migrated_engine, qif_id)["content_hash"] == "qif-hash"


class TestMatcherThroughTheSplit:
    def test_a_net_pay_schedule_matches_the_split_through_its_own_leg(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        expected = client.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": SALARY,
                "amount": "2500.00",
                "date": ON.isoformat(),
                "payee": "EXAMPLE PAYROLL",
                "status": "expected",
            },
        ).json()["id"]
        head = _ok(_split(client, _paycheck(client, migrated_engine), PAYCHECK_LINES))[
            "transaction_id"
        ]
        # An expected on the line's account never settles against the split.
        on_line = client.post(
            "/transactions",
            json={
                "account": RETIREMENT,
                "category": SALARY,
                "amount": "600.00",
                "date": ON.isoformat(),
                "payee": "EXAMPLE PAYROLL",
                "status": "expected",
            },
        ).json()["id"]
        from purser import matching

        with purser.db.get_sessionmaker()() as session:
            matching.run_matching(session)
            session.commit()
        with migrated_engine.connect() as conn:
            matches = dict(
                conn.execute(
                    text(
                        "SELECT expected_id::text, posted_id::text FROM matches "
                        "WHERE state IN ('proposed', 'confirmed')"
                    )
                ).all()
            )
        revision = live_revision_id(head)
        assert matches.get(expected) in (revision, None) and revision in matches.values()
        assert on_line not in matches


class TestGuardsUnchanged:
    @pytest.mark.parametrize("split_outgoing", [True, False], ids=["outgoing", "incoming"])
    def test_confirm_transfer_preserves_a_split_on_either_side(
        self, seeded: None, client: TestClient, migrated_engine: Engine, split_outgoing: bool
    ) -> None:
        outgoing = _imported(client, migrated_engine, CHECKING, "-100.00", ON)
        incoming = _imported(client, migrated_engine, SAVINGS, "100.00", ON)
        original = outgoing if split_outgoing else incoming
        sign = "-" if split_outgoing else ""
        lines = [
            {"category": GROCERIES, "amount": f"{sign}75.00"},
            {"category": HOUSEHOLD, "amount": f"{sign}25.00"},
        ]
        head = _ok(_split(client, original, lines))["transaction_id"]
        other = incoming if split_outgoing else outgoing
        postings = _postings(migrated_engine, head)
        balances = _balances(client)
        resp = client.post(
            "/matching/confirm-transfer",
            json={"outgoing_id": outgoing, "incoming_id": incoming},
        )
        assert resp.status_code == 422
        assert "split transaction" in resp.json()["detail"]
        for tx_id in (head, other):
            row = _row(migrated_engine, tx_id)
            assert row["status"] == "posted" and row["superseded_by"] is None
        assert _postings(migrated_engine, head) == postings
        assert _balances(client) == balances

    def test_categorize_pass_and_transfer_pool_skip_user_splits(
        self, seeded: None, client: TestClient, migrated_engine: Engine, db_session: Session
    ) -> None:
        from purser import matching

        head = _ok(_split(client, _paycheck(client, migrated_engine), PAYCHECK_LINES))[
            "transaction_id"
        ]
        before = _postings(migrated_engine, head)
        assert client.post("/categorize/run").status_code == 200
        assert _postings(migrated_engine, head) == before
        pool = {str(t.id) for t in matching._one_sided_import_rows(db_session)}
        assert head not in pool
        # Reports: category lines count per category; the account line is
        # money moved to another account, never spending.
        from purser import ledger as ledger_service

        report = ledger_service.spending_summary(db_session, group_by="category", start=ON, end=ON)
        groups = {g["key"]: D(str(g["total"])) for g in report["groups"]}
        assert groups.get(TAXES) == D("900.00")
        assert RETIREMENT not in groups


# ---------------------------------------------------------------------------
# Properties (CLAUDE.md guardrail 3)
# ---------------------------------------------------------------------------

_cents = st.integers(min_value=-500_000, max_value=500_000).filter(lambda c: c != 0)


def _session() -> Session:
    return purser.db.get_sessionmaker()()


@st.composite
def _split_case(draw: st.DrawFn) -> tuple[Decimal, list[tuple[str, Decimal]], list[int]]:
    """A row amount and lines over categories and accounts summing to it;
    for each account line how many bank rows back it (0 = unbacked)."""
    targets = draw(
        st.lists(
            st.sampled_from([SALARY, TAXES, GROCERIES, f"[{SAVINGS}]", f"[{RETIREMENT}]"]),
            min_size=1,
            max_size=5,
        )
    )
    shares = [D(draw(_cents)) / 100 for _ in targets]
    closing = draw(st.sampled_from([HOUSEHOLD, f"[{LOAN}]"]))
    closing_share = D(draw(_cents)) / 100
    lines = [*zip(targets, shares, strict=True), (closing, closing_share)]
    amount = sum((s for _, s in lines), D(0))
    if amount == 0:
        lines[-1] = (closing, closing_share + D("1.00"))
        amount = sum((s for _, s in lines), D(0))
    backing = [
        draw(st.integers(min_value=0, max_value=3)) if t.startswith("[") else 0 for t, _ in lines
    ]
    return amount, lines, backing


def _bank_rows_for(engine: Engine, account: str, leg: Decimal, n: int, tag: str) -> list[str]:
    """``n`` posted bank rows on ``account`` summing to ``leg``."""
    if n == 0:
        return []
    parts = [(leg / n).quantize(D("0.01")) for _ in range(n - 1)]
    parts.append(leg - sum(parts, D(0)))
    out = []
    for i, part in enumerate(parts):
        if part == 0:
            return []
        out.append(
            _imported(
                None,  # type: ignore[arg-type]
                engine,
                account,
                str(part),
                ON,
                payee=f"BANK {tag} {i}",
                content_hash=f"{tag}-{i}",
            )
        )
    return out


class TestProperties:
    @settings(
        max_examples=25,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    @given(case=_split_case())
    def test_zero_sum_never_a_transfer_and_unsplit_restores_exactly(
        self,
        seeded: None,
        client: TestClient,
        migrated_engine: Engine,
        case: tuple[Decimal, list[tuple[str, Decimal]], list[int]],
    ) -> None:
        from purser import splits, transfers
        from purser.models import Transaction

        amount, lines, backing = case
        tag = uuid.uuid4().hex[:10]
        tx_id = _imported(
            client, migrated_engine, CHECKING, str(amount), ON, payee=f"P {tag}", content_hash=tag
        )
        original = _postings(migrated_engine, tx_id)
        body_lines = []
        backers: list[str] = []
        for i, ((target, share), n) in enumerate(zip(lines, backing, strict=True)):
            line: dict[str, Any] = {"category": target, "amount": str(share)}
            if n:
                ids = _bank_rows_for(migrated_engine, target[1:-1], -share, n, f"{tag}-{i}")
                if ids:
                    line["backing_ids"] = ids
                    backers.extend(ids)
            body_lines.append(line)
        snapshot = {b: (_postings(migrated_engine, b), _row(migrated_engine, b)) for b in backers}
        head = _ok(_split(client, tx_id, body_lines))["transaction_id"]
        with _session() as session:
            tx = session.get(Transaction, uuid.UUID(live_revision_id(head)))
            assert tx is not None
            assert sum((D(p.amount) for p in tx.postings), D(0)) == 0
            assert transfers.transfer_shape(tx) is None and not transfers.is_transfer(tx)
            assert splits.own_leg(tx) is not None
            # The lines read as written, merged or not.
            described = splits.describe_lines(session, tx)
            assert [(line["target"], line["amount"]) for line in described] == [
                (target, core_quantize(share)) for target, share in lines
            ]
        # Each merged row is the record now: its category leg moved to
        # clearing, which nets to zero (every date has passed).
        for b in backers:
            assert any(
                path == "equity.split_clearing" for path, _ in _postings(migrated_engine, _head(b))
            )
        assert _clearing(migrated_engine) == 0
        if backers:
            _unmerge_all(client, head)
        body = _ok(
            client.delete(
                f"/transactions/{_head(head)}/split", params={"category": "expenses.uncategorized"}
            )
        )
        assert _postings(migrated_engine, live_revision_id(body["transaction_id"])) == original
        assert body["restored_ids"] == []
        restored = sorted(
            (_postings(migrated_engine, _head(b)), _row(migrated_engine, b)["content_hash"])
            for b in backers
        )
        expected = sorted((p, r["content_hash"]) for p, r in snapshot.values())
        assert restored == expected
        for b in backers:
            assert _row(migrated_engine, _head(b))["status"] == "posted"
        assert _clearing(migrated_engine) == 0


class TestAccountPurge:
    def test_deleting_a_line_account_keeps_the_split_rows_bank_line(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        from purser.admin import account_delete
        from purser.models import Account

        tx_id = _paycheck(client, migrated_engine, content_hash="h-pay")
        backer = _imported(client, migrated_engine, SAVINGS, "600.00", ON, payee="SWEEP")
        lines = [
            {"category": SALARY, "amount": "4000.00"},
            {"category": TAXES, "amount": "-900.00"},
            {"category": f"[{SAVINGS}]", "amount": "-600.00", "backing_ids": [backer]},
        ]
        _ok(_split(client, tx_id, lines))
        with purser.db.get_sessionmaker()() as session:
            savings = session.query(Account).filter(Account.path == SAVINGS).one()
            summary = account_delete.execute_delete(session, savings, actor_token_id=None)
            session.commit()
        assert summary["splits_removed"] == 1
        items = client.get(
            "/transactions", params={"account": CHECKING, "status": ["posted"]}
        ).json()["items"]
        # The bank line survives on checking as a flat row (the split's
        # reversal went with the deleted account, so the first correction's
        # reversal stands beside it): the account still sums to the bank's.
        assert _balances(client)[CHECKING] == D("2500.00")
        assert any(D(i["amount"]) == D("2500.00") and not i["split_lines"] for i in items)
        # The bank line stands as a flat row (a merge's and its unmerge's
        # corrections of the split stay behind it, never its head).
        heads = [i for i in items if i["id"] == tx_id]
        assert len(heads) == 1 and not heads[0]["split_lines"]
        detail = _ok(client.get(f"/transactions/{tx_id}"))
        assert detail["id"] == tx_id and D(detail["amount"]) == D("2500.00")
