"""Splits against real imports (issue #590, decision 118): re-importing after a
split or an un-split adds nothing, a pending backing row that later posts
under a new identity never counts twice, the "split like last time?" card,
and the MCP tools.

Synthetic data only. Feed rows are dated relative to today: the pending
lifecycle and the card window count from it.
"""

import itertools
import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

import purser.db
from tests.conftest import now, today
from tests.test_feed import FeedHarness, _serve_accounts
from tests.test_mcp import LiveServer, _mcp_call

D = Decimal
CHECKING, RETIREMENT = "assets.checking", "assets.retirement"
SALARY, TAXES = "income.salary", "expenses.taxes"
PAYROLL = "EXAMPLE PAYROLL"


def _epoch(days_ago: int) -> int:
    return int((now() - timedelta(days=days_ago)).timestamp())


def _row(tx_id: str, days_ago: int, amount: str, desc: str, *, pending: bool = False) -> dict:
    row: dict[str, Any] = {
        "id": tx_id,
        "posted": _epoch(days_ago),
        "amount": amount,
        "description": desc,
        "payee": desc,
    }
    if pending:
        row["pending"] = True
    return row


@pytest.fixture
def harness(clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> FeedHarness:
    return FeedHarness(client, monkeypatch)


def _categories(client: TestClient) -> None:
    for name, type_, path in (
        ("Salary", "category_income", SALARY),
        ("Taxes", "category_expense", TAXES),
    ):
        resp = client.post("/categories", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text


def _map(harness: FeedHarness, cid: str, external_id: str, path: str, type_: str) -> None:
    resp = harness.client.post(
        f"/connections/{cid}/map",
        json={
            "external_id": external_id,
            "create": {"name": external_id, "type": type_, "path": path},
        },
    )
    assert resp.status_code == 200, resp.text


def _connect(harness: FeedHarness, accounts: dict[str, list[dict]]) -> str:
    _serve_accounts(harness, accounts)
    cid = harness.connect()
    _categories(harness.client)
    _map(harness, cid, "Demo Checking", CHECKING, "checking")
    _map(harness, cid, "Demo 401k", RETIREMENT, "savings")
    return cid


def _live(client: TestClient, path: str) -> list[dict[str, Any]]:
    return list(
        client.get(
            "/transactions",
            params={"account": path, "status": ["pending", "posted"], "limit": 200},
        ).json()["items"]
    )


def _balance(client: TestClient, path: str) -> Decimal:
    return sum((D(r["amount"]) for r in _live(client, path)), D(0))


def _count(engine: Engine, sql: str, **params: Any) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(sql), params).scalar())


def _lines(backing: list[str], amount: str = "-600.00", gross: str = "4000.00") -> list[dict]:
    return [
        {"category": SALARY, "amount": gross},
        {"category": TAXES, "amount": "-900.00"},
        {"category": f"[{RETIREMENT}]", "amount": amount, "backing_ids": backing},
    ]


class TestReimport:
    def test_split_and_unsplit_then_resync_adds_nothing(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        accounts = {
            "Demo Checking": [_row("pay", 5, "2500.00", PAYROLL)],
            "Demo 401k": [
                _row("fa", 4, "250.00", "FUND A", pending=True),
                _row("fb", 4, "350.00", "FUND B", pending=True),
            ],
        }
        cid = _connect(harness, accounts)
        harness.sync(cid)
        client = harness.client
        (pay,) = _live(client, CHECKING)
        funds = [r["id"] for r in _live(client, RETIREMENT)]
        rows_before = _count(migrated_engine, "SELECT COUNT(*) FROM transactions")
        resp = client.put(f"/transactions/{pay['id']}/split", json={"lines": _lines(funds)})
        assert resp.status_code == 200, resp.text
        head = resp.json()["transaction_id"]
        assert _balance(client, RETIREMENT) == D("600.00")

        stats = harness.sync(cid)
        assert stats["imported"] == 0, stats
        assert _balance(client, RETIREMENT) == D("600.00")
        assert _balance(client, CHECKING) == D("2500.00")

        _unmerge_all(client, head)
        assert client.delete(f"/transactions/{_head(head)}/split").status_code == 200
        stats = harness.sync(cid)
        assert stats["imported"] == 0, stats
        assert _balance(client, RETIREMENT) == D("600.00")
        assert _balance(client, CHECKING) == D("2500.00")
        # split, its merge's re-point, the unmerge's and the unsplit: each a
        # reversal + replacement; the pending records changed in place.
        assert _count(migrated_engine, "SELECT COUNT(*) FROM transactions") == rows_before + 8

    def test_a_pending_backing_row_that_posts_under_a_new_identity_counts_once(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """A pending record whose bank posts it under a new identity: the
        posted row takes its place in the merge (#1042 A4)."""
        pay = [_row("pay", 5, "2500.00", PAYROLL)]
        cid = _connect(
            harness,
            {"Demo Checking": pay, "Demo 401k": [_row("fa", 4, "600.00", "CONTRIB", pending=True)]},
        )
        harness.sync(cid)
        client = harness.client
        (pay_row,) = _live(client, CHECKING)
        (fund,) = _live(client, RETIREMENT)
        resp = client.put(
            f"/transactions/{pay_row['id']}/split", json={"lines": _lines([fund["id"]])}
        )
        head = resp.json()["transaction_id"]
        # The bank posts it with another date and text: a new identity.
        _serve_accounts(
            harness,
            {"Demo Checking": pay, "Demo 401k": [_row("fa2", 3, "600.00", "CONTRIB POSTED")]},
        )
        stats = harness.sync(cid)
        assert stats["merges_carried"] == 1, stats
        assert _balance(client, RETIREMENT) == D("600.00")  # not 1200
        with migrated_engine.connect() as conn:
            pending_next = conn.execute(
                text("SELECT superseded_by FROM transactions WHERE id = :id"), {"id": fund["id"]}
            ).scalar()
        posted = _head(str(pending_next))
        (record,) = _live(client, RETIREMENT)
        assert record["id"] == fund["id"] and record["merge"] is not None
        detail = client.get(f"/transactions/{_head(head)}").json()
        assert detail["split"]["lines"][2]["backing_ids"] == [fund["id"]]
        # Undone, the posted row comes back with its category; the pending stays void.
        _unmerge_all(client, _head(head))
        body = client.delete(f"/transactions/{_head(head)}/split").json()
        assert body["restored_ids"] == []
        assert client.get(f"/transactions/{_head(posted)}").json()["status"] == "posted"
        assert _balance(client, RETIREMENT) == D("600.00")

    def test_a_backing_row_posted_under_the_same_identity_carries_the_merge(
        self, harness: FeedHarness
    ) -> None:
        pay = [_row("pay", 5, "2500.00", PAYROLL)]
        fund = _row("fa", 4, "600.00", "CONTRIB", pending=True)
        cid = _connect(harness, {"Demo Checking": pay, "Demo 401k": [fund]})
        harness.sync(cid)
        client = harness.client
        (pay_row,) = _live(client, CHECKING)
        (fund_row,) = _live(client, RETIREMENT)
        client.put(f"/transactions/{pay_row['id']}/split", json={"lines": _lines([fund_row["id"]])})
        posted = {k: v for k, v in fund.items() if k != "pending"}
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": [posted]})
        stats = harness.sync(cid)
        # The posted row takes the pending's identity and its place.
        assert stats["imported"] == 1 and stats["merges_carried"] == 1, stats
        assert _balance(client, RETIREMENT) == D("600.00")
        (record,) = _live(client, RETIREMENT)
        assert record["status"] == "posted" and record["merge"] is not None
        again = harness.sync(cid)
        assert again["imported"] == 0 and _balance(client, RETIREMENT) == D("600.00")

    def test_a_pending_record_posted_for_another_amount_is_unmerged(
        self, harness: FeedHarness
    ) -> None:
        """A4: the posted amount differs: the merge is undone, the entry
        waits again, and Needs attention says so."""
        pay = [_row("pay", 5, "2500.00", PAYROLL)]
        cid = _connect(
            harness,
            {"Demo Checking": pay, "Demo 401k": [_row("fa", 4, "600.00", "CONTRIB", pending=True)]},
        )
        harness.sync(cid)
        client = harness.client
        (pay_row,) = _live(client, CHECKING)
        (fund,) = _live(client, RETIREMENT)
        client.put(f"/transactions/{pay_row['id']}/split", json={"lines": _lines([fund["id"]])})
        _serve_accounts(
            harness,
            {"Demo Checking": pay, "Demo 401k": [_row("fa2", 3, "590.00", "CONTRIB POSTED")]},
        )
        stats = harness.sync(cid)
        assert stats["merges_undone"] == 1, stats
        # The entry counts again beside the posted row: 600 + 590.
        assert _balance(client, RETIREMENT) == D("1190.00")
        (item,) = client.get("/merges", params={"account": RETIREMENT}).json()
        assert len(item["undone"]) == 1 and len(item["entries"]) == 1

    def test_a_pending_record_that_vanishes_is_unmerged(self, harness: FeedHarness) -> None:
        pay = [_row("pay", 5, "2500.00", PAYROLL)]
        cid = _connect(
            harness,
            {"Demo Checking": pay, "Demo 401k": [_row("fa", 4, "600.00", "CONTRIB", pending=True)]},
        )
        harness.sync(cid)
        client = harness.client
        (pay_row,) = _live(client, CHECKING)
        (fund,) = _live(client, RETIREMENT)
        client.put(f"/transactions/{pay_row['id']}/split", json={"lines": _lines([fund["id"]])})
        _serve_accounts(harness, {"Demo Checking": pay, "Demo 401k": []})
        stats = harness.sync(cid)
        assert stats["merges_undone"] == 1, stats
        assert _balance(client, RETIREMENT) == D("600.00")  # the entry alone, waiting


# Hypothesis examples share one database (admin_client resets it per test,
# not per example), so every example needs its own payees: a random tag
# reduced modulo 10,000 collided now and then and failed the nightly run
# (#1040).
_TAGS = itertools.count(1)


def _qif(tag: int, pay: Decimal, contribution: Decimal) -> str:
    day = 1 + tag % 27
    return (
        "!Account\nNChecking\nTBank\n^\n!Type:Bank\n"
        f"D3/{day}'26\nT{pay}\nPSynthetic Payroll {tag}\nC*\n^\n"
        "!Account\nNRetirement\nTBank\n^\n!Type:Bank\n"
        f"D3/{day}'26\nT{contribution}\nPSynthetic Contribution {tag}\nC*\n^\n"
    )


class TestReimportProperty:
    @settings(
        max_examples=8,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    @given(
        pay=st.integers(min_value=200_00, max_value=900_000).map(lambda c: D(c) / 100),
        contribution=st.integers(min_value=1_00, max_value=100_00).map(lambda c: D(c) / 100),
        unsplit=st.booleans(),
    )
    def test_reimport_is_idempotent_after_split_and_unsplit(
        self,
        admin_client: TestClient,
        pay: Decimal,
        contribution: Decimal,
        unsplit: bool,
    ) -> None:
        client = admin_client
        for name, type_, path in (
            ("Checking", "checking", CHECKING),
            ("Ret", "savings", RETIREMENT),
        ):
            client.post("/accounts", json={"name": name, "type": type_, "path": path})
        for name, type_, path in (("Salary", "category_income", SALARY),):
            client.post("/categories", json={"name": name, "type": type_, "path": path})
        tag = next(_TAGS)
        body = {
            "content": _qif(tag, pay, contribution),
            "account_map": {"Checking": CHECKING, "Retirement": RETIREMENT},
        }
        assert client.post("/import/qif", json=body).status_code == 200
        payee = f"Synthetic Payroll {tag}"
        (pay_row,) = [r for r in _live(client, CHECKING) if r["payee"] == payee]
        (contrib,) = [
            r for r in _live(client, RETIREMENT) if r["payee"] == f"Synthetic Contribution {tag}"
        ]
        balances = (_balance(client, CHECKING), _balance(client, RETIREMENT))
        lines = [
            {"category": SALARY, "amount": str(pay + contribution)},
            {
                "category": f"[{RETIREMENT}]",
                "amount": str(-contribution),
                "backing_ids": [contrib["id"]],
            },
        ]
        resp = client.put(f"/transactions/{pay_row['id']}/split", json={"lines": lines})
        assert resp.status_code == 200, resp.text
        if unsplit:
            head = resp.json()["transaction_id"]
            _unmerge_all(client, head)
            assert client.delete(f"/transactions/{_head(head)}/split").status_code == 200
        again = client.post("/import/qif", json=body).json()
        assert again["imported"] == 0, again
        assert (_balance(client, CHECKING), _balance(client, RETIREMENT)) == balances


def _head(tx_id: str) -> str:
    from purser import lineage

    with purser.db.get_sessionmaker()() as session:
        found = lineage.current_rows(session, [uuid.UUID(tx_id)])
    return str(found[uuid.UUID(tx_id)])


def _unmerge_all(client: TestClient, head: str) -> None:
    detail = client.get(f"/transactions/{_head(head)}").json()
    for merge_id in {line.get("merge_id") for line in detail["split"]["lines"]} - {None}:
        assert client.delete(f"/merges/{merge_id}").status_code == 200


def _cards(client: TestClient, status: str = "all") -> list[dict[str, Any]]:
    resp = client.get(
        "/suggestions", params={"kind": "split", "status": status, "include_snoozed": True}
    )
    assert resp.status_code == 200, resp.text
    return list(resp.json())


class TestSplitLikeLastTime:
    def _first_split(self, harness: FeedHarness, extra: list[dict] | None = None) -> str:
        cid = _connect(
            harness,
            {
                "Demo Checking": [_row("pay1", 20, "2500.00", PAYROLL)],
                "Demo 401k": [],
            },
        )
        harness.sync(cid)
        (pay,) = _live(harness.client, CHECKING)
        resp = harness.client.put(f"/transactions/{pay['id']}/split", json={"lines": _lines([])})
        assert resp.status_code == 200, resp.text
        return cid

    def test_a_new_paycheck_gets_a_card_and_accepting_applies_it(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        cid = self._first_split(harness)
        client = harness.client
        assert _cards(client) == []
        _serve_accounts(
            harness,
            {
                "Demo Checking": [
                    _row("pay1", 20, "2500.00", PAYROLL),
                    _row("pay2", 6, "2550.00", PAYROLL),
                ],
                "Demo 401k": [_row("c2", 5, "600.00", "CONTRIB")],
            },
        )
        harness.sync(cid)
        (card,) = _cards(client, "open")
        draft = card["draft"]
        assert D(draft["amount"]) == D("2550.00")
        lines = {line["target"]: line for line in draft["lines"]}
        # The 50.00 difference goes to the largest category line.
        assert D(lines[SALARY]["amount"]) == D("4050.00")
        assert D(lines[TAXES]["amount"]) == D("-900.00")
        (contribution,) = [r for r in _live(client, RETIREMENT) if not r["split_account_path"]]
        assert lines[f"[{RETIREMENT}]"]["backing_ids"] == [contribution["id"]]
        assert "like last time" in card["headline"]
        # Never automatic: the row is still flat.
        assert client.get(f"/transactions/{draft['transaction_id']}").json()["split_lines"] == 0

        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        split_id = resp.json()["split_transaction_id"]
        assert client.get(f"/transactions/{split_id}").json()["split_lines"] == 3
        assert _balance(client, RETIREMENT) == D("1200.00")  # two paychecks, each counted once
        (decided,) = _cards(client)
        assert decided["status"] == "accepted" and decided["result_entity_id"] == split_id
        # A later sync does not propose it again.
        harness.sync(cid)
        assert len(_cards(client)) == 1

    def test_reject_is_remembered_and_counterparty_scope_stops_the_payee(
        self, harness: FeedHarness
    ) -> None:
        cid = self._first_split(harness)
        client = harness.client
        rows = [_row("pay1", 20, "2500.00", PAYROLL), _row("pay2", 6, "2500.00", PAYROLL)]
        _serve_accounts(harness, {"Demo Checking": rows, "Demo 401k": []})
        harness.sync(cid)
        (card,) = _cards(client, "open")
        resp = client.post(
            f"/suggestions/{card['id']}/decide",
            json={"decision": "reject", "reject_scope": "counterparty"},
        )
        assert resp.status_code == 200, resp.text
        rows.append(_row("pay3", 2, "2500.00", PAYROLL))
        _serve_accounts(harness, {"Demo Checking": rows, "Demo 401k": []})
        harness.sync(cid)
        assert [c["status"] for c in _cards(client)] == ["rejected"]

    def test_the_payees_alias_group_counts_as_the_payee(self, harness: FeedHarness) -> None:
        """A bank that words the payroll another way gets the card once a
        rename aliased the two payees (decision 46), and a rejection of the
        payee holds for the whole group (decision 130)."""
        from purser import rules as rules_service

        cid = self._first_split(harness)
        client = harness.client
        reworded = "EXAMPLE PAYROLL DIR DEP"
        rows = [_row("pay1", 20, "2500.00", PAYROLL), _row("pay2", 6, "2500.00", reworded)]
        _serve_accounts(harness, {"Demo Checking": rows, "Demo 401k": []})
        harness.sync(cid)
        assert _cards(client) == []  # another payee, not aliased yet

        def payee_of(description: str) -> uuid.UUID:
            (row,) = [r for r in _live(client, CHECKING) if r["description"] == description]
            with purser.db.get_sessionmaker()() as session:
                return uuid.UUID(
                    str(
                        session.execute(
                            text("SELECT payee_id FROM transactions WHERE id = :id"),
                            {"id": row["id"]},
                        ).scalar_one()
                    )
                )

        # What a rename's apply-history does: alias the reworded payee onto
        # the one the split was made under.
        with purser.db.get_sessionmaker()() as session:
            rules_service.alias_payee(
                session, source_id=payee_of(reworded), target_id=payee_of(PAYROLL), token=None
            )
            session.commit()
        harness.sync(cid)
        (card,) = _cards(client, "open")
        assert card["draft"]["transaction_id"] == next(
            r["id"] for r in _live(client, CHECKING) if r["description"] == reworded
        )
        resp = client.post(
            f"/suggestions/{card['id']}/decide",
            json={"decision": "reject", "reject_scope": "counterparty"},
        )
        assert resp.status_code == 200, resp.text
        # Rejected under the reworded payee, it stops the original wording too.
        rows.append(_row("pay3", 2, "2500.00", PAYROLL))
        _serve_accounts(harness, {"Demo Checking": rows, "Demo 401k": []})
        harness.sync(cid)
        assert [c["status"] for c in _cards(client)] == ["rejected"]

    def test_splitting_the_row_by_hand_withdraws_the_card(self, harness: FeedHarness) -> None:
        cid = self._first_split(harness)
        client = harness.client
        rows = [_row("pay1", 20, "2500.00", PAYROLL), _row("pay2", 6, "2500.00", PAYROLL)]
        _serve_accounts(harness, {"Demo Checking": rows, "Demo 401k": []})
        harness.sync(cid)
        (card,) = _cards(client, "open")
        row_id = card["draft"]["transaction_id"]
        head = client.get(f"/transactions/{row_id}").json()
        target = head["id"] if head["status"] == "posted" else row_id
        resp = client.put(
            f"/transactions/{target}/split",
            json={
                "lines": [
                    {"category": SALARY, "amount": "3000.00"},
                    {"category": TAXES, "amount": "-500.00"},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        (closed,) = _cards(client)
        assert closed["status"] == "withdrawn"

    def test_edit_then_accept_applies_edited_lines(self, harness: FeedHarness) -> None:
        cid = self._first_split(harness)
        client = harness.client
        rows = [_row("pay1", 20, "2500.00", PAYROLL), _row("pay2", 6, "2500.00", PAYROLL)]
        _serve_accounts(harness, {"Demo Checking": rows, "Demo 401k": []})
        harness.sync(cid)
        (card,) = _cards(client, "open")
        edited = [
            {"target": SALARY, "amount": "3100.00"},
            {"target": TAXES, "amount": "-600.00"},
        ]
        resp = client.post(
            f"/suggestions/{card['id']}/decide",
            json={"decision": "edit_then_accept", "edits": {"lines": edited}},
        )
        assert resp.status_code == 200, resp.text
        split_id = resp.json()["split_transaction_id"]
        assert client.get(f"/transactions/{split_id}").json()["split_lines"] == 2

    def _history(
        self, harness: FeedHarness, splits: list[tuple[int, str, str]]
    ) -> tuple[str, list[dict]]:
        """Paychecks a person split, each ``(days_ago, amount, gross)``: the
        gross to Salary, the rest to Taxes. Returns the connection and the
        feed rows, for a later sync to extend."""
        rows = [
            _row(f"split{i}", days, amount, PAYROLL) for i, (days, amount, _) in enumerate(splits)
        ]
        cid = _connect(harness, {"Demo Checking": rows, "Demo 401k": []})
        harness.sync(cid)
        live = _live(harness.client, CHECKING)
        for days, amount, gross in splits:
            day = (today() - timedelta(days=days)).isoformat()
            (row,) = [r for r in live if r["date"] == day]
            taxes = str(D(amount) - D(gross))
            lines = [{"category": SALARY, "amount": gross}, {"category": TAXES, "amount": taxes}]
            resp = harness.client.put(f"/transactions/{row['id']}/split", json={"lines": lines})
            assert resp.status_code == 200, resp.text
        return cid, rows

    def _sync_new(self, harness: FeedHarness, cid: str, rows: list[dict], new: list[dict]) -> None:
        _serve_accounts(harness, {"Demo Checking": rows + new, "Demo 401k": []})
        harness.sync(cid)

    def test_the_closest_split_wins_over_the_newest(self, harness: FeedHarness) -> None:
        """#1078: a bonus split after the last paycheck does not become the
        next paycheck's template."""
        cid, rows = self._history(
            harness, [(40, "3000.00", "3900.00"), (20, "45000.00", "70000.00")]
        )
        self._sync_new(harness, cid, rows, [_row("pay", 6, "3010.00", PAYROLL)])
        (card,) = _cards(harness.client, "open")
        assert D(card["draft"]["template_amount"]) == D("3000.00")
        lines = {line["target"]: D(line["amount"]) for line in card["draft"]["lines"]}
        assert lines == {SALARY: D("3910.00"), TAXES: D("-900.00")}

    @pytest.mark.parametrize(
        "amount",
        [
            "45000.00",  # a bonus beside paychecks
            "250.00",  # a reimbursement beside paychecks
            "-3000.00",  # money going the other way
        ],
    )
    def test_no_card_when_nothing_is_close(self, harness: FeedHarness, amount: str) -> None:
        cid, rows = self._history(harness, [(40, "3000.00", "3900.00")])
        self._sync_new(harness, cid, rows, [_row("other", 6, amount, PAYROLL)])
        assert _cards(harness.client) == []

    def test_a_paycheck_moving_a_few_percent_still_gets_its_card(
        self, harness: FeedHarness
    ) -> None:
        cid, rows = self._history(harness, [(40, "3000.00", "3900.00")])
        self._sync_new(harness, cid, rows, [_row("pay", 6, "3240.00", PAYROLL)])
        (card,) = _cards(harness.client, "open")
        assert D(card["draft"]["template_amount"]) == D("3000.00")

    def test_an_equal_amount_tie_takes_the_newest(self, harness: FeedHarness) -> None:
        cid, rows = self._history(harness, [(40, "3000.00", "3900.00"), (25, "3000.00", "4000.00")])
        self._sync_new(harness, cid, rows, [_row("pay", 6, "3000.00", PAYROLL)])
        (card,) = _cards(harness.client, "open")
        lines = {line["target"]: D(line["amount"]) for line in card["draft"]["lines"]}
        assert lines == {SALARY: D("4000.00"), TAXES: D("-1000.00")}

    def test_an_open_card_from_a_far_off_split_is_withdrawn(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A card made before #1078 from the newest split, however far off its
        amount, is withdrawn at the next sweep."""
        from purser import splits

        cid, rows = self._history(harness, [(20, "45000.00", "70000.00")])
        with monkeypatch.context() as before_1078:
            before_1078.setattr(splits, "TEMPLATE_MAX_DIFFERENCE", D("1"))
            self._sync_new(harness, cid, rows, [_row("pay", 6, "3010.00", PAYROLL)])
        (card,) = _cards(harness.client, "open")
        assert D(card["draft"]["template_amount"]) == D("45000.00")
        harness.sync(cid)
        (closed,) = _cards(harness.client)
        assert closed["status"] == "withdrawn"

    def test_a_qif_imported_last_split_proposes_nothing(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        from purser import ledger as ledger_service
        from purser.core import ledger as core

        cid = _connect(harness, {"Demo Checking": [], "Demo 401k": []})
        harness.sync(cid)
        with purser.db.get_sessionmaker()() as session:
            salary = ledger_service.resolve_account(session, SALARY)
            taxes = ledger_service.resolve_account(session, TAXES)
            ledger_service.create_split_transaction(
                session,
                account_ref=CHECKING,
                amount=D("2500.00"),
                lines=[
                    core.SplitLine(salary.id, D("3400.00")),
                    core.SplitLine(taxes.id, D("-900")),
                ],
                date=today() - timedelta(days=20),
                payee_name=PAYROLL,
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
            )
            session.commit()
        _serve_accounts(
            harness, {"Demo Checking": [_row("pay2", 6, "2500.00", PAYROLL)], "Demo 401k": []}
        )
        harness.sync(cid)
        assert _cards(harness.client) == []


class TestRegisterRow:
    """#1080: a list row carries what its category cell needs: a split's
    lines (target and amount, a settled [Account] line by its account) and
    the id of an open "split like last time?" card for the row, with no
    query per row."""

    def _paychecks(self, harness: FeedHarness) -> str:
        """Two hand-split paychecks whose 401(k) line a contribution row
        settles, then two newer paychecks that each get a card."""
        rows = {
            "Demo Checking": [
                _row("pay1", 30, "2500.00", PAYROLL),
                _row("pay2", 16, "2500.00", PAYROLL),
                _row("pay3", 9, "2500.00", PAYROLL),
                _row("pay4", 8, "2500.00", PAYROLL),
            ],
            "Demo 401k": [
                _row("c1", 29, "600.00", "CONTRIB"),
                _row("c2", 15, "600.00", "CONTRIB"),
            ],
        }
        cid = _connect(harness, rows)
        harness.sync(cid)
        client = harness.client
        contributions = {r["date"]: r["id"] for r in _live(client, RETIREMENT)}
        pays = sorted(_live(client, CHECKING), key=lambda r: r["date"])
        for pay, contribution in zip(pays[:2], sorted(contributions), strict=True):
            resp = client.put(
                f"/transactions/{pay['id']}/split",
                json={"lines": _lines([contributions[contribution]])},
            )
            assert resp.status_code == 200, resp.text
        harness.sync(cid)
        return cid

    def test_a_split_row_lists_its_lines_and_a_settled_line_by_its_account(
        self, harness: FeedHarness
    ) -> None:
        self._paychecks(harness)
        splits = [r for r in _live(harness.client, CHECKING) if r["split_lines"]]
        assert len(splits) == 2
        for row in splits:
            assert {(line["target"], D(line["amount"])) for line in row["split_brief"]} == {
                (SALARY, D("4000.00")),
                (TAXES, D("-900.00")),
                (f"[{RETIREMENT}]", D("-600.00")),
            }
            assert row["split_card_id"] is None
        flat = [r for r in _live(harness.client, CHECKING) if not r["split_lines"]]
        assert flat and all(r["split_brief"] == [] for r in flat)
        # A caller that withholds amounts gets the lines' targets, not their amounts.
        resp = harness.client.get(
            "/transactions", params={"account": CHECKING, "withhold": "amount"}
        )
        assert resp.status_code == 200, resp.text
        (withheld, _) = [r for r in resp.json()["items"] if r["split_lines"]]
        assert {line["target"] for line in withheld["split_brief"]} == {
            SALARY,
            TAXES,
            f"[{RETIREMENT}]",
        }
        assert all(line.get("amount") is None for line in withheld["split_brief"])
        assert all(side.get("amount") is None for side in withheld["transfer_clearing"]["sides"])

    def test_an_account_line_says_whether_a_bank_row_settles_it(self, harness: FeedHarness) -> None:
        """#1114: a list row's account line carries `unbacked`, as the
        detail's line does: a settled line is not, one no row settles is,
        and a category line never is."""
        self._paychecks(harness)
        client = harness.client
        newest = max(
            (r for r in _live(client, CHECKING) if not r["split_lines"]), key=lambda r: r["date"]
        )
        resp = client.put(f"/transactions/{newest['id']}/split", json={"lines": _lines([])})
        assert resp.status_code == 200, resp.text
        splits = [r for r in _live(client, CHECKING) if r["split_lines"]]
        assert len(splits) == 3
        waiting = []
        for row in splits:
            detail = client.get(f"/transactions/{row['id']}").json()
            described = {
                (line["target"], D(line["amount"])): line["unbacked"]
                for line in detail["split"]["lines"]
            }
            briefed = {
                (line["target"], D(line["amount"])): line["unbacked"] for line in row["split_brief"]
            }
            assert briefed == described
            assert briefed[(SALARY, D("4000.00"))] is False
            assert briefed[(TAXES, D("-900.00"))] is False
            waiting.append(briefed[(f"[{RETIREMENT}]", D("-600.00"))])
        assert sorted(waiting) == [False, False, True]

    def test_a_row_with_an_open_card_names_it_until_it_is_decided(
        self, harness: FeedHarness
    ) -> None:
        self._paychecks(harness)
        client = harness.client
        cards = {c["draft"]["transaction_id"]: c["id"] for c in _cards(client, "open")}
        assert len(cards) == 2
        named = {r["id"]: r["split_card_id"] for r in _live(client, CHECKING) if r["split_card_id"]}
        assert {_head(row_id): card for row_id, card in cards.items()} == named
        snoozed, rejected = sorted(cards.values())
        resp = client.post(f"/suggestions/{snoozed}/decide", json={"decision": "snooze"})
        assert resp.status_code == 200, resp.text
        resp = client.post(f"/suggestions/{rejected}/decide", json={"decision": "reject"})
        assert resp.status_code == 200, resp.text
        # A snoozed card is hidden on its row as in the inbox; a decided one is gone.
        assert [r for r in _live(client, CHECKING) if r["split_card_id"]] == []

    def test_the_list_does_not_query_per_row(self, harness: FeedHarness) -> None:
        from sqlalchemy import event

        self._paychecks(harness)
        client = harness.client
        dates = sorted({r["date"] for r in _live(client, CHECKING)})
        statements: list[str] = []

        def seen(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
            statements.append(statement)

        def count(start: str, end: str) -> int:
            statements.clear()
            engine = purser.db.get_engine()
            event.listen(engine, "before_cursor_execute", seen)
            try:
                resp = client.get(
                    "/transactions",
                    params={"account": CHECKING, "start": start, "end": end, "limit": 200},
                )
            finally:
                event.remove(engine, "before_cursor_execute", seen)
            assert resp.status_code == 200, resp.text
            items = resp.json()["items"]
            shown = len(statements)
            splits = sum(1 for r in items if r["split_brief"])
            cards = sum(1 for r in items if r["split_card_id"])
            assert splits == cards == len(items) // 2
            return shown

        # One split and one card, then two of each: the same statements.
        one = count(dates[1], dates[2])
        both = count(dates[0], dates[3])
        assert both == one


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


class TestMcp:
    def test_split_and_unsplit_tools(
        self, harness: FeedHarness, live_server: LiveServer, migrated_engine: Engine
    ) -> None:
        cid = _connect(
            harness,
            {
                "Demo Checking": [_row("pay", 5, "2500.00", PAYROLL)],
                "Demo 401k": [_row("c", 4, "600.00", "CONTRIB")],
            },
        )
        harness.sync(cid)
        client = harness.client
        (pay,) = _live(client, CHECKING)
        (contribution,) = _live(client, RETIREMENT)
        operator = client.post("/tokens", json={"name": "operator", "scopes": ["read", "write"]})
        reader = client.post("/tokens", json={"name": "reader", "scopes": ["read"]})
        lines = [
            {"category": SALARY, "amount": "4000.00"},
            {"category": TAXES, "amount": "-900.00", "memo": "withholding"},
            {"category": f"[{RETIREMENT}]", "amount": "-600.00"},
        ]
        (denied,) = _mcp_call(
            live_server.url,
            reader.json()["token"],
            [("split_transaction", {"transaction_id": pay["id"], "lines": lines})],
        )
        assert "error" in denied
        dry, split = _mcp_call(
            live_server.url,
            operator.json()["token"],
            [
                (
                    "split_transaction",
                    {"transaction_id": pay["id"], "lines": lines, "dry_run": True},
                ),
                ("split_transaction", {"transaction_id": pay["id"], "lines": lines}),
            ],
        )
        assert dry["dry_run"] is True
        # The unbacked account line lists the exact candidate to back it.
        assert dry["lines"][2]["candidates"][0]["id"] == contribution["id"]
        head = split["transaction_id"]
        before = client.get(f"/transactions/{head}").json()
        assert before["split"]["lines"][2]["unbacked"] is True
        backed = [*lines[:2], {**lines[2], "backing_ids": [contribution["id"]]}]
        # Same lines, only backing_ids differ: the line and the row are
        # merged (#1042). A posted split keeps its ID through the correction.
        (resplit,) = _mcp_call(
            live_server.url,
            operator.json()["token"],
            [("split_transaction", {"transaction_id": head, "lines": backed})],
        )
        assert resplit["backing_added"] == [contribution["id"]]
        head = resplit["transaction_id"]
        assert head == pay["id"]
        (detail,) = _mcp_call(
            live_server.url,
            operator.json()["token"],
            [("get_transaction", {"transaction_id": head})],
        )
        assert detail["split"]["account"] == CHECKING
        line = detail["split"]["lines"][2]
        merge_id = line.pop("merge_id")
        assert line == {
            "category": f"[{RETIREMENT}]",
            "amount": "-600.0000",
            "backing_ids": [contribution["id"]],
        }
        (refused,) = _mcp_call(
            live_server.url,
            operator.json()["token"],
            [("unsplit_transaction", {"transaction_id": head})],
        )
        assert "unmerge" in str(refused)
        (unmerged,) = _mcp_call(
            live_server.url, operator.json()["token"], [("unmerge", {"merge_id": merge_id})]
        )
        (unsplit,) = _mcp_call(
            live_server.url,
            operator.json()["token"],
            [("unsplit_transaction", {"transaction_id": _head(head)})],
        )
        assert unmerged["unmerged"] is True
        assert unsplit["transaction_id"]
        assert _balance(client, RETIREMENT) == D("600.00")
        assert (
            _count(
                migrated_engine,
                "SELECT COUNT(*) FROM audit_log WHERE action = 'transaction.split'",
            )
            == 1
        )
        assert (
            _count(migrated_engine, "SELECT COUNT(*) FROM audit_log WHERE action = 'merge.create'")
            == 1
        )
