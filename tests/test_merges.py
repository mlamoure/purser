"""Merges: a destination's bank rows settle split entries (issue #1042,
decision 185) — the acceptance of the issue and its amendments A2-A12.

Synthetic data only: a fictional payroll, a checking account and a
feed-holdings 401(k) whose one fund is worth 100.00. Rows are dated relative
to the pinned clock's today.
"""

import ast
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

import purser.db
from purser import digest, merges
from purser.models import AuditLog, Event, Merge
from tests.conftest import now, today
from tests.test_feed import FeedHarness, account_of, multi_payload_of
from tests.test_migration_merges import Ledger
from tests.test_splits_feed import CHECKING, PAYROLL, _live, _row

D = Decimal
PLAN = "assets.plan"
HELD = ({"id": "h-1", "symbol": "EXFND", "shares": "1", "market_value": "100.00"},)


@pytest.fixture
def harness(clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> FeedHarness:
    return FeedHarness(client, monkeypatch)


def _payload(pays: list[dict], plan_rows: list[dict], plan_cash: str) -> dict:
    stamp = int(now().timestamp())
    checking = account_of(pays, account_id="Demo Checking", balance="2500.00")
    broker = account_of(
        plan_rows,
        account_id="PLAN-1",
        balance=str(D("100.00") + D(plan_cash)),
        balance_date=stamp,
    )
    broker["holdings"] = list(HELD)
    return multi_payload_of([checking, broker])


def _connect(harness: FeedHarness, pays: list[dict], *, plan_type: str = "brokerage") -> str:
    harness.use_payload(_payload(pays, [], "0.00"))
    cid = harness.connect()
    harness.sync(cid)
    client = harness.client
    resp = client.post(
        "/categories", json={"name": "Salary", "type": "category_income", "path": "income.salary"}
    )
    assert resp.status_code == 201, resp.text
    for external_id, path, type_ in (
        ("Demo Checking", CHECKING, "checking"),
        ("PLAN-1", PLAN, plan_type),
    ):
        resp = client.post(
            f"/connections/{cid}/map",
            json={
                "external_id": external_id,
                "create": {"name": external_id, "type": type_, "path": path},
            },
        )
        assert resp.status_code == 200, resp.text
    harness.sync(cid)
    return cid


def _split(client: TestClient, row_id: str, line: str) -> str:
    amount = D(next(r for r in _live(client, CHECKING) if r["id"] == row_id)["amount"])
    resp = client.put(
        f"/transactions/{row_id}/split",
        json={
            "lines": [
                {"category": "income.salary", "amount": str(amount - D(line))},
                {"category": f"[{PLAN}]", "amount": line},
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    split_id = str(resp.json()["transaction_id"])
    # The write's answer reads the lines as GET does (the rehearsal found
    # `unbacked: false` on every account line of a PUT).
    (written,) = [x for x in resp.json()["lines"] if x["kind"] == "account"]
    read = client.get(f"/transactions/{split_id}").json()
    (stored,) = [x for x in read["split"]["lines"] if x["kind"] == "account"]
    assert written["unbacked"] == stored["unbacked"]
    return split_id


def _register(client: TestClient, path: str = PLAN) -> list[dict[str, Any]]:
    return list(
        client.get(
            "/transactions",
            params={"account": path, "status": ["pending", "posted"], "limit": 200},
        ).json()["items"]
    )


def _balance(client: TestClient, path: str = PLAN) -> Decimal:
    return sum((D(r["amount"]) for r in _register(client, path)), D(0))


def _true_ups(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT COUNT(*) FROM brokerage_true_ups")).scalar())


def _net_worth(client: TestClient, on: Any) -> Decimal:
    resp = client.get("/networth", params={"as_of": on.isoformat()})
    assert resp.status_code == 200, resp.text
    return D(resp.json()["net_worth"])


def _two_checks(harness: FeedHarness) -> tuple[str, str, str, list[dict]]:
    """Two deposits on one day from one payer, split A (plan -100.00) and B
    (plan -200.00), ten days ago."""
    pays = [
        _row("reg", 10, "700.00", PAYROLL),
        _row("bonus", 10, "1400.00", PAYROLL),
    ]
    cid = _connect(harness, pays)
    client = harness.client
    rows = sorted(
        (r for r in _live(client, CHECKING) if r["payee"] == PAYROLL), key=lambda r: r["amount"]
    )
    a = _split(client, rows[0]["id"], "-100.00")
    b = _split(client, rows[1]["id"], "-200.00")
    return cid, a, b, pays


class TestManyToOne:
    def test_two_checks_one_contribution_merge_dry_run_then_real(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        cid, a, b, pays = _two_checks(harness)
        client = harness.client
        # Counted at once: the plan holds the two entries.
        assert _balance(client) == D("300.00")
        worth_before = _net_worth(client, now().date())
        # A sync before the row: the true-up holds the waiting entries back.
        first = harness.sync(cid)
        assert _true_ups(migrated_engine) == 0, first
        # The plan's ONE row for both, nine days after the checks.
        harness.use_payload(_payload(pays, [_row("c", 1, "300.00", "CONTRIBUTION")], "300.00"))
        result = harness.sync(cid)
        assert result.get("split_backing_attached", 0) == 0  # never automatic
        assert _true_ups(migrated_engine) == 0
        # The register's list shows both sides, and the combination the
        # evidence supports (decision 227): the row and the two entries that
        # sum exactly to it, nine days before it.
        (item,) = client.get("/merges", params={"account": PLAN}).json()
        assert sorted(D(e["amount"]) for e in item["entries"]) == [D("100.00"), D("200.00")]
        assert [e["no_counterpart"] for e in item["entries"]] == [False, False]
        assert item["reconcile_count"] == 0
        (row,) = item["rows"]
        assert D(row["amount"]) == D("300.00")
        (found,) = item["combinations"]
        assert found["row"] == row
        assert sorted(e["transaction_id"] for e in found["entries"]) == sorted([a, b])
        assert {e["days_from_row"] for e in found["entries"]} == {-9}
        assert (D(found["total"]), D(found["difference"])) == (D("300.00"), D("0.00"))
        assert found["same_payee"] is True
        types = client.get("/attention/summary").json()["types"]
        assert next(t["count"] for t in types if t["key"] == "split_entries") == 1
        # Merged as listed: the combination's entries (with their lines)
        # and its row.
        body = {
            "entries": [
                {"transaction_id": e["transaction_id"], "line": e["line"]} for e in found["entries"]
            ],
            "row_ids": [found["row"]["transaction_id"]],
            "dry_run": True,
        }
        preview = client.post("/merges", json=body)
        assert preview.status_code == 200, preview.text
        assert preview.json()["dry_run"] is True and D(preview.json()["amount"]) == D("300.00")
        with migrated_engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM merges")).scalar() == 0
        between = now().date() - timedelta(days=5)
        worth_between = _net_worth(client, between)
        made = client.post("/merges", json={**body, "dry_run": False})
        assert made.status_code == 200, made.text
        merge_id = made.json()["merge_id"]
        assert made.json()["created_at"] is not None
        assert made.json()["created_at"] == client.get(f"/merges/{merge_id}").json()["created_at"]
        # The net worth breakdown never lists the clearing account; its
        # money in transit is in the totals.
        on_day = client.get("/networth", params={"as_of": between.isoformat()}).json()
        assert all("split_clearing" not in b["path"] for b in on_day["breakdown"])
        # The register shows ONE row, on the bank's date, covering A and B.
        (record,) = _register(client)
        assert record["date"] == (now().date() - timedelta(days=1)).isoformat()
        assert D(record["amount"]) == D("300.00")
        assert record["merge"]["merge_id"] == merge_id
        assert sorted(D(c["amount"]) for c in record["merge"]["covers"]) == [
            D("100.00"),
            D("200.00"),
        ]
        # Balances unchanged, income unchanged, net worth today unchanged.
        assert _balance(client) == D("300.00")
        assert _balance(client, CHECKING) == D("2100.00")
        assert _net_worth(client, now().date()) == worth_before
        # History never dips between the split's date and the bank's: the
        # money in transit counts in net worth.
        assert _net_worth(client, between) == worth_between
        again = harness.sync(cid)
        assert again.get("balance_true_ups", []) == []
        assert _true_ups(migrated_engine) == 0
        assert client.get("/merges", params={"account": PLAN}).json() == []

    def test_unmerge_restores_the_category_and_both_entries_wait(
        self, harness: FeedHarness
    ) -> None:
        cid, a, b, pays = _two_checks(harness)
        client = harness.client
        harness.use_payload(_payload(pays, [_row("c", 1, "300.00", "CONTRIBUTION")], "300.00"))
        harness.sync(cid)
        (item,) = client.get("/merges", params={"account": PLAN}).json()
        row_id = item["rows"][0]["transaction_id"]
        before = next(r for r in _register(client) if r["id"] == row_id)["category_path"]
        made = client.post(
            "/merges",
            json={
                "entries": [{"transaction_id": a}, {"transaction_id": b}],
                "row_ids": [row_id],
            },
        ).json()
        resp = client.delete(f"/merges/{made['merge_id']}")
        assert resp.status_code == 200, resp.text
        rows = _register(client)
        record = next(r for r in rows if r["split_lines"] == 0)
        assert record["category_path"] == before and record["merge"] is None
        states = sorted(r["split_entry"] for r in rows if r["split_lines"])
        assert states == ["waiting", "waiting"]
        assert _balance(client) == D("600.00")  # both sides counted until merged again
        (again,) = client.get("/merges", params={"account": PLAN}).json()
        assert len(again["entries"]) == 2


class TestOneToOne:
    def test_the_paycheck_row_nine_days_later_is_matched_at_import(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        pays = [_row("pay", 10, "2500.00", PAYROLL)]
        cid = _connect(harness, pays)
        client = harness.client
        (pay,) = [r for r in _live(client, CHECKING) if r["payee"] == PAYROLL]
        split_id = _split(client, pay["id"], "-600.00")
        harness.use_payload(_payload(pays, [_row("c", 1, "600.00", "CONTRIBUTION")], "600.00"))
        result = harness.sync(cid)
        assert result["split_backing_attached"] == 1
        assert result.get("balance_true_ups", []) == []
        assert _true_ups(migrated_engine) == 0
        (record,) = _register(client)
        assert record["date"] == (now().date() - timedelta(days=1)).isoformat()
        assert record["merge"]["automatic"] is True
        assert _balance(client) == D("600.00")
        cards = client.get("/suggestions", params={"kind": "split_backing", "status": "all"}).json()
        assert [(c["status"], c["source"]) for c in cards] == [("accepted", "automatic")]
        # Done for you, with Undo.
        (done,) = client.get("/suggestions/attached-automatically").json()
        resp = client.post(f"/suggestions/{done['suggestion_id']}/undo")
        assert resp.status_code == 200, resp.text
        assert _balance(client) == D("1200.00")
        # Remembered: the next sync does not match them again.
        assert harness.sync(cid).get("split_backing_attached", 0) == 0
        del split_id


def _head(tx_id: str) -> str:
    from purser import lineage

    with purser.db.get_sessionmaker()() as session:
        return str(lineage.current_rows(session, [uuid.UUID(tx_id)])[uuid.UUID(tx_id)])


def _cards(client: TestClient, status: str = "all") -> list[dict[str, Any]]:
    resp = client.get(
        "/suggestions",
        params={"kind": "split_backing", "status": status, "include_snoozed": True},
    )
    assert resp.status_code == 200, resp.text
    return list(resp.json())


def _pay_split(harness: FeedHarness, pays: list[dict], lines: list[str]) -> tuple[str, list[str]]:
    """Connect with ``pays`` on checking and split each, oldest first, with
    one plan line of the given amount: (connection id, split ids)."""
    cid = _connect(harness, pays)
    client = harness.client
    mine = sorted(
        (r for r in _live(client, CHECKING) if r["payee"] == PAYROLL),
        key=lambda r: (r["date"], D(r["amount"])),
    )
    return cid, [_split(client, row["id"], line) for row, line in zip(mine, lines, strict=True)]


class TestCertainty:
    """A2: a split entry is settled one-to-one by the matcher's own rules."""

    @pytest.mark.parametrize("choice", ["inline", "before_0158", "edit", "edit_with_rule"])
    def test_chosen_category_waits_for_confirmation(
        self, harness: FeedHarness, migrated_engine: Engine, choice: str
    ) -> None:
        pays = [_row("pay", 10, "2500.00", PAYROLL)]
        cid, _ = _pay_split(harness, pays, ["-200.00"])
        client = harness.client
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        harness.use_payload(_payload(pays, [_row("c", 1, "200.00", "CONTRIBUTION")], "200.00"))
        harness.sync(cid)
        (bank,) = [r for r in _register(client) if r["payee"] == "CONTRIBUTION"]
        path = f"/transactions/{bank['id']}"
        body = {"category": "income.salary"}
        if choice in ("edit", "edit_with_rule"):
            preview = client.post(f"{path}/edit-preview", json=body)
            assert preview.status_code == 200, preview.text
            body.update(preview_token=preview.json()["preview_token"], retry_key=str(uuid.uuid4()))
            resp = client.post(f"{path}/edit-apply", json=body)
        else:
            resp = client.patch(path, json=body)
        assert resp.status_code == 200, resp.text
        if choice == "before_0158":
            # Migration 0158 did not backfill earlier choices. Keep the posted correction.
            with migrated_engine.begin() as conn:
                removed = conn.execute(
                    text("DELETE FROM category_choices WHERE stable_id = :id"), {"id": bank["id"]}
                )
                assert removed.rowcount == 1

        def register() -> tuple[str, Decimal, int]:
            rows = _register(client)
            (row,) = [r for r in rows if r["payee"] == "CONTRIBUTION"]
            return row["category_path"], _balance(client), len(rows)

        assert register() == ("income.salary", D("400.00"), 2)
        assert client.put("/config", json={"auto_match": "when_certain"}).status_code == 200
        if choice == "edit_with_rule":
            accounts = {a["path"]: a["id"] for a in client.get("/accounts").json()}
            rule = client.post(
                "/rules",
                json={
                    "type": "transfer_link",
                    "pair_account_a": accounts[CHECKING],
                    "pair_account_b": accounts[PLAN],
                    "match_field": "payee",
                    "match_mode": "prefix",
                    "match_text": PAYROLL,
                    "window_days": 14,
                },
            )
            assert rule.status_code == 201, rule.text
            active = client.post(
                f"/rules/{rule.json()['id']}/state", json={"state": "active", "confirm_links": 0}
            )
            assert active.status_code == 200, active.text
        harness.sync(cid)
        assert register() == ("income.salary", D("400.00"), 2)
        summary = client.get("/attention/summary").json()
        group = next(t for t in summary["types"] if t["key"] == "possible_transfers")
        assert {"kind": "split_backing", "count": 1} in group["kinds"]
        (card,) = _cards(client, "open")
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        assert register() == ("equity.split_clearing", D("200.00"), 1)

    def test_payee_edit_leaves_an_automatic_category_matchable(self, harness: FeedHarness) -> None:
        pays = [_row("pay", 10, "2500.00", PAYROLL)]
        cid, _ = _pay_split(harness, pays, ["-200.00"])
        client = harness.client
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        categories = {c["path"]: c["id"] for c in client.get("/categories").json()}
        rule = client.post(
            "/rules",
            json={
                "type": "categorize",
                "match_field": "description",
                "match_mode": "contains",
                "match_text": "CONTRIBUTION",
                "category_id": categories["income.salary"],
                "activate": True,
            },
        )
        assert rule.status_code == 201, rule.text
        harness.use_payload(_payload(pays, [_row("c", 1, "200.00", "CONTRIBUTION")], "200.00"))
        harness.sync(cid)
        (bank,) = [r for r in _register(client) if r["payee"] == "CONTRIBUTION"]
        assert bank["category_path"] == "income.salary"
        resp = client.patch(f"/transactions/{bank['id']}", json={"payee": "Plan deposit"})
        assert resp.status_code == 200, resp.text
        assert client.put("/config", json={"auto_match": "when_certain"}).status_code == 200
        assert harness.sync(cid)["split_backing_attached"] == 1
        assert _balance(client) == D("200.00")

    def test_a_pending_row_is_offered_never_matched_on_its_own(self, harness: FeedHarness) -> None:
        pays = [_row("pay", 10, "2500.00", PAYROLL)]
        cid, _ = _pay_split(harness, pays, ["-600.00"])
        client = harness.client
        harness.use_payload(
            _payload(pays, [_row("c", 1, "600.00", "CONTRIBUTION", pending=True)], "600.00")
        )
        assert harness.sync(cid).get("split_backing_attached", 0) == 0
        (card,) = _cards(client, "open")
        assert card["headline"].startswith("Match the 600.00 transaction")
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        (record,) = _register(client)
        assert record["merge"] is not None and record["status"] == "pending"
        assert _balance(client) == D("600.00")

    def test_oldest_entry_first_among_identical_paychecks(self, harness: FeedHarness) -> None:
        """Weekly pay of one amount: the row settles the oldest waiting entry
        (interchangeable, so balance-neutral), the newer one waits."""
        pays = [_row("w1", 12, "1000.00", PAYROLL), _row("w2", 5, "1000.00", PAYROLL)]
        cid, (first, second) = _pay_split(harness, pays, ["-100.00", "-100.00"])
        client = harness.client
        harness.use_payload(_payload(pays, [_row("c", 3, "100.00", "CONTRIBUTION")], "100.00"))
        assert harness.sync(cid)["split_backing_attached"] == 1
        (record,) = [r for r in _register(client) if r["merge"]]
        (covered,) = record["merge"]["covers"]
        assert covered["date"] == (now().date() - timedelta(days=12)).isoformat()
        waiting = [r for r in _register(client) if r["split_entry"] == "waiting"]
        assert (
            len(waiting) == 1
            and waiting[0]["date"] == (now().date() - timedelta(days=5)).isoformat()
        )
        del first, second

    def test_two_payers_alike_get_cards(self, harness: FeedHarness) -> None:
        """Two entries of one amount from different payers are not
        interchangeable: the row is a card for each, never automatic."""
        pays = [_row("a", 6, "1000.00", PAYROLL), _row("b", 6, "1100.00", "OTHER PAYROLL")]
        cid = _connect(harness, pays)
        client = harness.client
        for row in _live(client, CHECKING):
            if row["payee"] in (PAYROLL, "OTHER PAYROLL"):
                _split(client, row["id"], "-100.00")
        harness.use_payload(_payload(pays, [_row("c", 2, "100.00", "CONTRIBUTION")], "100.00"))
        assert harness.sync(cid).get("split_backing_attached", 0) == 0
        assert len(_cards(client, "open")) == 2

    def test_the_window_is_fourteen_days_after_the_split(self, harness: FeedHarness) -> None:
        pays = [_row("pay", 20, "2500.00", PAYROLL)]
        cid, _ = _pay_split(harness, pays, ["-600.00"])
        client = harness.client
        # 16 days after the split: outside the window, nothing is offered.
        harness.use_payload(_payload(pays, [_row("late", 4, "600.00", "CONTRIBUTION")], "600.00"))
        assert harness.sync(cid).get("split_backing_attached", 0) == 0
        assert _cards(client, "open") == []
        # 12 days after it: inside, matched on its own.
        harness.use_payload(
            _payload(
                pays,
                [
                    _row("late", 4, "600.00", "CONTRIBUTION"),
                    _row("in", 8, "600.00", "CONTRIBUTION"),
                ],
                "1200.00",
            )
        )
        assert harness.sync(cid)["split_backing_attached"] == 1

    def test_a_rejected_card_is_never_matched_on_its_own(self, harness: FeedHarness) -> None:
        pays = [_row("pay", 10, "2500.00", PAYROLL)]
        cid, _ = _pay_split(harness, pays, ["-600.00"])
        client = harness.client
        harness.use_payload(
            _payload(pays, [_row("c", 1, "600.00", "CONTRIBUTION", pending=True)], "600.00")
        )
        harness.sync(cid)
        (card,) = _cards(client, "open")
        client.post(f"/suggestions/{card['id']}/decide", json={"decision": "reject"})
        # The bank posts it (same identity): still not this entry's row.
        harness.use_payload(_payload(pays, [_row("c", 1, "600.00", "CONTRIBUTION")], "600.00"))
        assert harness.sync(cid).get("split_backing_attached", 0) == 0
        assert [c["status"] for c in _cards(client)] == ["rejected"]

    def test_three_fund_rows_from_one_fetch_merge_as_one_record(self, harness: FeedHarness) -> None:
        """A per-fund feed: one card for the day's set that sums to the line;
        accepted, one record of three rows."""
        pays = [_row("pay", 10, "2500.00", PAYROLL)]
        cid, _ = _pay_split(harness, pays, ["-600.00"])
        client = harness.client
        funds = [
            _row("fa", 2, "100.00", "FUND A"),
            _row("fb", 2, "200.00", "FUND B"),
            _row("fc", 2, "300.00", "FUND C"),
        ]
        harness.use_payload(_payload(pays, funds, "600.00"))
        assert harness.sync(cid).get("split_backing_attached", 0) == 0
        (card,) = _cards(client, "open")
        assert len(card["draft"]["rows"]) == 3
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        records = [r for r in _register(client) if r["merge"]]
        assert len(records) == 3 and len({r["merge"]["merge_id"] for r in records}) == 1
        assert _balance(client) == D("600.00")

    def test_under_recommend_a_certain_row_is_a_card(self, harness: FeedHarness) -> None:
        """The household option "Recommend" (#1047, decision 186): the row
        that would settle the entry on its own is offered instead."""
        pays = [_row("pay", 10, "2500.00", PAYROLL)]
        cid, _ = _pay_split(harness, pays, ["-600.00"])
        client = harness.client
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        harness.use_payload(_payload(pays, [_row("c", 1, "600.00", "CONTRIBUTION")], "600.00"))
        assert harness.sync(cid).get("split_backing_attached", 0) == 0
        (card,) = _cards(client, "open")
        resp = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        assert _balance(client) == D("600.00")


class TestWaiting:
    """A3: waiting entries, the true-up's hold, Keep, the drift check."""

    def test_true_up_holds_an_edited_file_split_until_kept(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        cid = _connect(harness, [])
        client = harness.client
        pay_day = today() - timedelta(days=20)
        imported = client.post(
            "/import/qif",
            json={
                "content": (
                    "!Account\nNFile Checking\nTBank\n^\n!Type:Bank\n"
                    f"D{pay_day:%m/%d/%Y}\nT700.00\nCX\nPExample File Deposit\n^\n"
                ),
                "account_map": {"File Checking": CHECKING},
            },
        )
        assert imported.status_code == 200, imported.text
        (pay,) = _live(client, CHECKING)
        split_id = _split(client, pay["id"], "-100.00")
        assert _balance(client) == D("100.00")

        harness.use_payload(_payload([], [], "100.00"))
        (adjusted,) = harness.sync(cid)["balance_true_ups"]
        assert D(adjusted["amount"]) == D("100.00")
        assert _balance(client) == D("200.00")
        (group,) = client.get("/merges", params={"account": PLAN}).json()
        (entry,) = group["entries"]
        assert entry["transaction_id"] == split_id and entry["no_counterpart"] is True

        kept = client.post("/merges/keep", json={"entries": [{"transaction_id": split_id}]})
        assert kept.status_code == 200, kept.text
        assert client.get("/merges", params={"account": PLAN}).json() == []
        (adjusted,) = harness.sync(cid)["balance_true_ups"]
        assert D(adjusted["amount"]) == D("-100.00")
        assert _balance(client) == D("100.00")
        assert harness.sync(cid).get("balance_true_ups", []) == []
        assert _true_ups(migrated_engine) == 2

    def test_keep_ends_the_hold_and_the_true_up_corrects_it(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        pays = [_row("pay", 30, "2500.00", PAYROLL)]
        cid, (split_id,) = _pay_split(harness, pays, ["-600.00"])
        client = harness.client
        result = harness.sync(cid)
        assert result.get("balance_true_ups", []) == []  # held
        # Thirty days old with no row that fits: history for the account's
        # reconciliation, with Keep (decision 228), never Needs attention's.
        (item,) = client.get("/merges", params={"account": PLAN}).json()
        assert item["entries"][0]["no_counterpart"] is True
        assert item["entries"][0]["waiting_days"] == 30
        assert (item["reconcile_count"], item["combinations"]) == (1, [])
        with purser.db.get_sessionmaker()() as session:
            from purser import attention

            picture = attention.picture(session, kind="split_entries")
        assert picture["groups"] == []
        types = client.get("/attention/summary").json()["types"]
        assert next(t["count"] for t in types if t["key"] == "split_entries") == 0
        resp = client.post("/merges/keep", json={"entries": [{"transaction_id": split_id}]})
        assert resp.status_code == 200, resp.text
        assert resp.json()["kind"] == "kept"
        (state,) = [r["split_entry"] for r in _register(client) if r["split_lines"]]
        assert state == "kept"
        (adjusted,) = harness.sync(cid)["balance_true_ups"]
        assert D(adjusted["amount"]) == D("-600.00")
        assert client.get("/merges", params={"account": PLAN}).json() == []

    def test_keep_on_a_manual_holdings_brokerage_and_no_true_up(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """A connected brokerage whose holdings are kept by hand (no deposit
        rows: a plan that never reports contributions): its entries wait
        and Keep ends that; the true-up, off there, never books anything."""
        pays = [_row("pay", 30, "2500.00", PAYROLL)]
        cid, (split_id,) = _pay_split(harness, pays, ["-600.00"])
        client = harness.client
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE accounts SET holdings_source = 'manual', balance_true_up = false "
                    "WHERE path = :p"
                ),
                {"p": PLAN},
            )
        harness.sync(cid)
        (item,) = client.get("/merges", params={"account": PLAN}).json()
        assert [e["transaction_id"] for e in item["entries"]] == [split_id]
        resp = client.post("/merges/keep", json={"entries": [{"transaction_id": split_id}]})
        assert resp.status_code == 200, resp.text
        assert resp.json()["kind"] == "kept"
        assert resp.json()["created_at"] is not None
        harness.sync(cid)
        assert client.get("/merges", params={"account": PLAN}).json() == []
        assert _true_ups(migrated_engine) == 0
        assert _balance(client) == D("600.00")

    def test_a_destination_with_no_feed_is_never_waiting(self, harness: FeedHarness) -> None:
        """Rule 7 / A12: an account without a feed keeps the entry as it is,
        and Needs attention has nothing to say about it."""
        pays = [_row("pay", 40, "2500.00", PAYROLL)]
        cid = _connect(harness, pays)
        client = harness.client
        resp = client.post(
            "/accounts", json={"name": "FSA", "type": "savings", "path": "assets.fsa"}
        )
        assert resp.status_code in (200, 201), resp.text
        (pay,) = [r for r in _live(client, CHECKING) if r["payee"] == PAYROLL]
        resp = client.put(
            f"/transactions/{pay['id']}/split",
            json={
                "lines": [
                    {"category": "income.salary", "amount": "2600.00"},
                    {"category": "[assets.fsa]", "amount": "-100.00"},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        harness.sync(cid)
        assert client.get("/merges").json() == []
        (row,) = _register(client, "assets.fsa")
        assert row["split_entry"] == "no_feed"
        summary = client.get("/attention/summary").json()
        (entry_type,) = [t for t in summary["types"] if t["key"] == "split_entries"]
        assert entry_type["count"] == 0

    def test_the_drift_check_names_the_waiting_entries(self, harness: FeedHarness) -> None:
        """On a checking or savings destination the lag is explained, not
        warned about."""
        pays = [_row("pay", 3, "2500.00", PAYROLL)]
        cid, _ = _connect_savings(harness, pays)
        client = harness.client
        (pay,) = [r for r in _live(client, CHECKING) if r["payee"] == PAYROLL]
        _split(client, pay["id"], "-600.00")
        harness.sync(cid)
        harness.sync(cid)
        with purser.db.get_sessionmaker()() as session:
            row = session.execute(
                select(AuditLog)
                .where(AuditLog.action == "connection.sync")
                .order_by(AuditLog.at.desc())
                .limit(1)
            ).scalar_one()
            block = row.before_after["after"]["balance_drift"]
            drifts = session.execute(select(Event).where(Event.type == "balance.drift")).all()
        (explained,) = [o for o in block.values() if "bank_pending" in o]
        assert D(explained["pending"]) - D(explained["bank_pending"]) == D("600.00")
        assert explained.get("delta") is None
        assert drifts == []


def _connect_savings(harness: FeedHarness, pays: list[dict]) -> tuple[str, None]:
    """Checking and a savings destination the bank reports at 0.00."""
    payload = multi_payload_of(
        [
            account_of(pays, account_id="Demo Checking", balance="2500.00"),
            account_of([], account_id="PLAN-1", balance="0.00"),
        ]
    )
    harness.use_payload(payload)
    cid = harness.connect()
    harness.sync(cid)
    client = harness.client
    client.post(
        "/categories", json={"name": "Salary", "type": "category_income", "path": "income.salary"}
    )
    for external_id, path, type_ in (
        ("Demo Checking", CHECKING, "checking"),
        ("PLAN-1", PLAN, "savings"),
    ):
        resp = client.post(
            f"/connections/{cid}/map",
            json={
                "external_id": external_id,
                "create": {"name": external_id, "type": type_, "path": path},
            },
        )
        assert resp.status_code == 200, resp.text
    harness.sync(cid)
    return cid, None


class TestRecords:
    """A5 and A8: what a merge holds and what it refuses."""

    def _merged(self, harness: FeedHarness) -> tuple[str, dict[str, Any], str]:
        cid, a, b, pays = _two_checks(harness)
        client = harness.client
        rows = [_row("c1", 4, "120.00", "CONTRIBUTION"), _row("c2", 2, "180.00", "CONTRIBUTION")]
        harness.use_payload(_payload(pays, rows, "300.00"))
        harness.sync(cid)
        (item,) = client.get("/merges", params={"account": PLAN}).json()
        made = client.post(
            "/merges",
            json={
                "entries": [{"transaction_id": a}, {"transaction_id": b}],
                "row_ids": [r["transaction_id"] for r in item["rows"]],
            },
        )
        assert made.status_code == 200, made.text
        return cid, made.json(), a

    def test_many_to_many_shows_on_its_latest_rows_date(self, harness: FeedHarness) -> None:
        _, made, _ = self._merged(harness)
        assert made["date"] == (now().date() - timedelta(days=2)).isoformat()
        assert len(made["rows"]) == 2 and len(made["entries"]) == 2
        assert _balance(harness.client) == D("300.00")

    def test_second_destination_returns_current_paycheck_heads(
        self, harness: FeedHarness, db_session: Session
    ) -> None:
        client = harness.client
        book = Ledger(db_session)
        splits = [
            book.backed_split(pay, 8, [(book.plan, plan, []), (book.hsa, hsa, [])])
            for pay, plan, hsa in [("700", "-100", "-20"), ("1400", "-200", "-40")]
        ]
        source_ids = [str(tx.stable_id) for tx in splits]
        destinations = [
            [str(book.row(account, amount, 2).id) for amount in amounts]
            for account, amounts in [(book.plan, ("120", "180")), (book.hsa, ("25", "35"))]
        ]
        db_session.commit()

        current_ids = set(source_ids)
        for row_ids in destinations:
            body = {"entries": [{"transaction_id": i} for i in source_ids], "row_ids": row_ids}
            preview = client.post("/merges", json={**body, "dry_run": True})
            assert preview.status_code == 200, preview.text
            assert {e["transaction_id"] for e in preview.json()["entries"]} == current_ids
            result = client.post("/merges", json=body)
            assert result.status_code == 200, result.text
            made = result.json()
            read = client.get(f"/merges/{made['merge_id']}").json()
            after = {e["transaction_id"] for e in made["entries"]}
            assert len(after) == 2 and after == current_ids
            assert after == {e["transaction_id"] for e in read["entries"]}
            assert {r["transaction_id"] for r in made["rows"]} == {
                r["transaction_id"] for r in read["rows"]
            }
            current_ids = after

    def test_a_record_and_a_merged_split_refuse_what_would_strand_the_merge(
        self, harness: FeedHarness
    ) -> None:
        _, made, a = self._merged(harness)
        client = harness.client
        record = made["rows"][0]["transaction_id"]
        a = _head(a)
        for resp in (
            client.post(f"/transactions/{record}/void", json={"note": "x"}),
            client.patch(f"/transactions/{record}", json={"category": "income.salary"}),
            client.delete(f"/transactions/{a}/split"),
        ):
            assert resp.status_code == 422, resp.text
            assert "undo" in resp.json()["detail"].lower(), resp.text

    def test_a_reconciliation_between_the_two_dates_is_allowed(self, harness: FeedHarness) -> None:
        pays = [_row("reg", 10, "700.00", PAYROLL), _row("bonus", 10, "1400.00", PAYROLL)]
        cid, _ = _connect_savings(harness, pays)
        client = harness.client
        rows = sorted(
            (r for r in _live(client, CHECKING) if r["payee"] == PAYROLL),
            key=lambda r: D(r["amount"]),
        )
        entries = [
            _split(client, rows[0]["id"], "-100.00"),
            _split(client, rows[1]["id"], "-200.00"),
        ]
        harness.use_payload(
            multi_payload_of(
                [
                    account_of(pays, account_id="Demo Checking", balance="2500.00"),
                    account_of(
                        [_row("c", 1, "300.00", "CONTRIBUTION")],
                        account_id="PLAN-1",
                        balance="300.00",
                    ),
                ]
            )
        )
        harness.sync(cid)
        (item,) = client.get("/merges", params={"account": PLAN}).json()
        made = client.post(
            "/merges",
            json={
                "entries": [{"transaction_id": e} for e in entries],
                "row_ids": [item["rows"][0]["transaction_id"]],
            },
        )
        assert made.status_code == 200, made.text
        plan = next(x for x in client.get("/accounts").json() if x["path"] == PLAN)
        resp = client.post(
            f"/accounts/{plan['id']}/reconcile",
            json={
                "as_of": (now().date() - timedelta(days=6)).isoformat(),
                "statement_balance": "0.00",
            },
        )
        # Nothing about a merge holds a reconcile back (decision 215).
        assert resp.status_code == 200, resp.text
        resp = client.post(
            f"/accounts/{plan['id']}/reconcile",
            json={"as_of": now().date().isoformat(), "statement_balance": "300.00"},
        )
        assert resp.status_code in (200, 201), resp.text

    def test_one_event_announces_a_one_to_one_match(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """merge.created and no split_backing event beside it (#1597)."""
        pays = [_row("pay", 10, "2500.00", PAYROLL)]
        cid, _ = _pay_split(harness, pays, ["-600.00"])
        harness.use_payload(_payload(pays, [_row("c", 1, "600.00", "CONTRIBUTION")], "600.00"))
        harness.sync(cid)
        with migrated_engine.connect() as conn:
            types = [
                t
                for (t,) in conn.execute(
                    text(
                        "SELECT type FROM events WHERE type LIKE 'merge.%'"
                        " OR type LIKE 'transaction.split_backing%'"
                    )
                )
            ]
        assert types == ["merge.created"]
        with purser.db.get_sessionmaker()() as session:
            backed = digest.whats_new(session)["splits_backed"]
            (merge,) = session.query(Merge).all()
            (entry,) = merges.covers(session, merge)
            (row,) = merges.record_rows(session, merge)
        assert backed == {
            "count": 1,
            "lines": [
                {
                    "transaction_id": entry["transaction_id"],
                    "row_id": str(row.id),
                    "account": PLAN,
                    "amount": "600.0000",
                    "date": row.date.isoformat(),
                }
            ],
            "truncated": False,
        }


class TestPurges:
    def test_deleting_the_destination_unmerges_first(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        from purser.admin import account_delete
        from purser.models import Account

        pays = [_row("pay", 10, "2500.00", PAYROLL)]
        cid, _ = _pay_split(harness, pays, ["-600.00"])
        harness.use_payload(_payload(pays, [_row("c", 1, "600.00", "CONTRIBUTION")], "600.00"))
        assert harness.sync(cid)["split_backing_attached"] == 1
        with purser.db.get_sessionmaker()() as session:
            plan = session.query(Account).filter(Account.path == PLAN).one()
            account_delete.execute_delete(session, plan, actor_token_id=None)
            session.commit()
        with migrated_engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM merges")).scalar() == 0
            clearing = conn.execute(
                text(
                    "SELECT COALESCE(SUM(p.amount), 0) FROM postings p JOIN accounts a ON "
                    "a.id = p.account_id JOIN transactions t ON t.id = p.transaction_id "
                    "WHERE a.path = 'equity.split_clearing' AND t.status IN ('pending','posted')"
                )
            ).scalar()
        assert D(clearing) == 0
        # The checking account's balance, and nothing on it not cleared: the
        # figure a reconcile to the bank's 2,500.00 compares with (#1635).
        checking = next(
            a
            for a in harness.client.get("/accounts", params={"include_balances": True}).json()
            if a["path"] == CHECKING
        )
        assert D(checking["balance"]) == D("2500.00")
        shown = harness.client.get(f"/accounts/{checking['id']}").json()
        summary = shown["bank_snapshot"]["comparison"]
        assert (summary["not_cleared_count"], D(summary["cleared_balance"])) == (0, D("2500.00"))
        reconciled = harness.client.post(
            f"/accounts/{checking['id']}/reconcile",
            json={"as_of": today().isoformat(), "statement_balance": "2500.00", "dry_run": True},
        )
        assert reconciled.status_code == 200, reconciled.text
        assert D(reconciled.json()["adjustment"]) == 0


class TestConcurrency:
    """A10: the account first, then the splits, the rows, the card."""

    def test_two_merges_of_one_row_queue_and_the_second_is_refused(
        self, harness: FeedHarness
    ) -> None:
        import threading

        from purser import merges

        cid, a, b, pays = _two_checks(harness)
        harness.use_payload(_payload(pays, [_row("c", 1, "300.00", "CONTRIBUTION")], "300.00"))
        harness.sync(cid)
        (item,) = harness.client.get("/merges", params={"account": PLAN}).json()
        row_id = item["rows"][0]["transaction_id"]
        refs = [merges.EntryRef(uuid.UUID(a)), merges.EntryRef(uuid.UUID(b))]
        first = purser.db.get_sessionmaker()()
        merges.merge(first, entries=refs, row_ids=[uuid.UUID(row_id)], token=None)
        outcome: dict[str, Any] = {}

        def second() -> None:
            with purser.db.get_sessionmaker()() as session:
                try:
                    merges.merge(
                        session,
                        entries=refs,
                        row_ids=[uuid.UUID(row_id)],
                        token=None,
                    )
                    session.commit()
                    outcome["ok"] = True
                except Exception as exc:  # recorded for the assertion
                    outcome["error"] = str(exc)
                    session.rollback()

        thread = threading.Thread(target=second)
        thread.start()
        thread.join(timeout=1.5)
        assert thread.is_alive()  # waiting for the account the first holds
        # The automatic pass never waits for a person: it skips the account.
        with purser.db.get_sessionmaker()() as session:
            from purser import split_backing

            assert split_backing.settle_arrivals(session) == 0
            session.rollback()
        first.commit()
        first.close()
        thread.join(timeout=30)
        assert not thread.is_alive()
        assert "ok" not in outcome and "error" in outcome, outcome


class TestPurgeAndReplay:
    def test_a_feed_purge_unmerges_and_the_replay_merges_again(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """A8: the feed purge of the destination unmerges the merge whose
        record it deletes; replaying the archive brings the row back by its
        bank identity and the merge is made again."""
        from purser.admin import feed_repair
        from purser.models import Account

        cid, a, b, pays = _two_checks(harness)
        client = harness.client
        harness.use_payload(_payload(pays, [_row("c", 1, "300.00", "CONTRIBUTION")], "300.00"))
        harness.sync(cid)
        (item,) = client.get("/merges", params={"account": PLAN}).json()
        made = client.post(
            "/merges",
            json={
                "entries": [{"transaction_id": a}, {"transaction_id": b}],
                "row_ids": [item["rows"][0]["transaction_id"]],
            },
        )
        assert made.status_code == 200, made.text
        with purser.db.get_sessionmaker()() as session:
            plan = session.query(Account).filter(Account.path == PLAN).one()
            feed_repair.execute_purge(
                session, plan, since=None, actor_token_id=None, include_corrections=True
            )
            session.commit()
            first = session.get(Merge, uuid.UUID(made.json()["merge_id"]))
            assert first is not None and first.unmerge_reason == "purge"
        assert _balance(client) == D("300.00")  # the two entries wait again
        with purser.db.get_sessionmaker()() as session:
            connection, fetch_ids = feed_repair.replay_plan(session, cid, None)
            totals = feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        assert totals.get("merges_remade") == 1, totals
        (record,) = [r for r in _register(client) if r["merge"]]
        assert len(record["merge"]["covers"]) == 2
        assert _balance(client) == D("300.00")
        del connection


class TestRecheck:
    def test_a_transfer_counterpart_arriving_later_takes_the_match_back(
        self, harness: FeedHarness
    ) -> None:
        """For 7 days after an automatic match, a row that turns out to be
        one side of a transfer is unmerged exactly and offered as a card,
        never matched on its own again."""
        pays = [_row("pay", 10, "2500.00", PAYROLL)]
        cid, _ = _pay_split(harness, pays, ["-600.00"])
        client = harness.client
        harness.use_payload(_payload(pays, [_row("c", 1, "600.00", "CONTRIBUTION")], "600.00"))
        assert harness.sync(cid)["split_backing_attached"] == 1
        # Checking's side of a 600.00 move to the plan arrives a sync later.
        later = [*pays, _row("t", 1, "-600.00", "MOVE TO PLAN")]
        harness.use_payload(_payload(later, [_row("c", 1, "600.00", "CONTRIBUTION")], "600.00"))
        result = harness.sync(cid)
        assert result.get("split_backing_attached", 0) == 0
        (card,) = _cards(client, "open")
        assert card["draft"]["taken_back"] is True
        assert [r for r in _register(client) if r["merge"]] == []
        assert harness.sync(cid).get("split_backing_attached", 0) == 0
        with purser.db.get_sessionmaker()() as session:
            taken_back = digest.whats_new(session)["splits_unattached"]
            ended = session.query(Event).filter(Event.type == "merge.removed").one().payload
            events_beside = session.query(Event).filter(
                Event.type.like("transaction.split_backing%")
            )
            assert events_beside.count() == 0
        assert taken_back == {
            "count": 1,
            "lines": [
                {
                    "transaction_id": ended["split_ids"][0],
                    "row_id": ended["row_ids"][0],
                    "account": PLAN,
                }
            ],
            "truncated": False,
        }


def test_every_reason_a_merge_ended_is_a_named_constant() -> None:
    """``merges`` lists every value written to ``merges.unmerge_reason``, and
    each caller names its reason from that list (#1599)."""
    assert (merges.REASON_MATCH_UNDONE, merges.REASON_SPLIT, merges.REASON_UNSPLIT) == (
        "match.unmatch",
        "transaction.split",
        "transaction.unsplit",
    )
    literal: list[str] = []
    for source in sorted(Path(purser.__file__).parent.rglob("*.py")):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else None
            name = node.func.id if isinstance(node.func, ast.Name) else name
            if name != "unmerge":
                continue
            literal += [
                f"{source.name}:{node.lineno}"
                for keyword in node.keywords
                if keyword.arg == "reason" and isinstance(keyword.value, ast.Constant)
            ]
    assert literal == []
