"""Categorizing many transactions in one call (issue #797): REST
``POST /transactions/categorize`` and MCP ``categorize_transactions``, one
service function (``categorize.set_categories``).

Each row is categorized as ``update_transaction`` would: a pending row in
place, a posted row by a reversal and a replacement, one audit row each. A
refused row never stops the others, ``dry_run`` writes nothing, and the
ledger invariants hold for any batch (property test). Synthetic data only;
dates come from the pinned clock (#533).
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from purser import categorize
from tests.conftest import today
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_mcp import live_server as live_server

CHECKING = "assets.checking"
SAVINGS = "assets.savings"
OLD_CARD = "liabilities.old_card"
UNCATEGORIZED = "expenses.uncategorized"
DINING = "expenses.dining"
GROCERIES = "expenses.groceries"
CATEGORIES = (UNCATEGORIZED, DINING, GROCERIES)


@pytest.fixture
def seeded(admin_client: TestClient) -> TestClient:
    for name, type_, path in [
        ("Everyday", "checking", CHECKING),
        ("Reserve", "savings", SAVINGS),
        ("Old Card", "credit_card", OLD_CARD),
    ]:
        resp = admin_client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    for name, path in [
        ("Uncategorized", UNCATEGORIZED),
        ("Dining", DINING),
        ("Groceries", GROCERIES),
    ]:
        resp = admin_client.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )
        assert resp.status_code == 201, resp.text
    return admin_client


def _row(
    session: Session,
    *,
    status: str = "posted",
    category: str = UNCATEGORIZED,
    account: str = CHECKING,
    amount: str = "-12.50",
    days_ago: int = 3,
) -> str:
    """A QIF-shaped imported row (origin import, no bank fetch)."""
    from purser import ledger
    from purser.core import ledger as core

    tx = ledger.create_flat_transaction(
        session,
        account_ref=account,
        category_ref=category,
        amount=Decimal(amount),
        date=today() - timedelta(days=days_ago),
        payee_name="Example Payee",
        description="SYNTHETIC ROW",
        requested_status=core.Status(status),
        origin=core.Origin.IMPORT,
        token=None,
        content_hash=uuid.uuid4().hex,
    )
    session.flush()
    return str(tx.id)


def _categorize(client: TestClient, **body: Any) -> dict[str, Any]:
    resp = client.post("/transactions/categorize", json=body)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _category(client: TestClient, tx_id: str) -> str | None:
    detail = client.get(f"/transactions/{tx_id}").json()
    return detail.get("category_path")


def _counts(engine: Engine) -> dict[str, int]:
    """What a write would change: transactions, postings, change audit rows."""
    with engine.connect() as conn:
        return {
            table: int(conn.execute(text(sql)).scalar_one())
            for table, sql in {
                "transactions": "SELECT count(*) FROM transactions",
                "postings": "SELECT count(*) FROM postings",
                "audit": "SELECT count(*) FROM audit_log WHERE kind = 'change'",
            }.items()
        }


def _audit_count(engine: Engine, action: str, entity_id: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT count(*) FROM audit_log WHERE kind = 'change' AND action = :a "
                    "AND entity_id = CAST(:e AS uuid)"
                ),
                {"a": action, "e": entity_id},
            ).scalar_one()
        )


def _close(engine: Engine, path: str, *, closed: bool = True) -> None:
    """Close (or reopen) an account directly: closing through the API asks
    for a zero balance, which these rows do not have."""
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE accounts SET closed_at = CASE WHEN :c THEN now() END WHERE path = :p"),
            {"c": closed, "p": path},
        )


def _running_balances(conn: Any) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            text(
                "SELECT account_id, transaction_id, balance FROM account_running_balances "
                "ORDER BY account_id, transaction_id"
            )
        ).all()
    ]


def _assert_ledger_holds(engine: Engine) -> None:
    """Postings of every live row sum to zero per currency, every reversal
    negates the row it reverses, and the stored running balances are what a
    rebuild from scratch derives (the batch marks them once, not per row)."""
    from purser import balances

    with Session(engine) as session:
        stored = _running_balances(session.connection())
        dirty = session.execute(
            text("SELECT running_dirty_from FROM balance_watermark")
        ).scalar_one_or_none()
        assert dirty is None
        balances.rebuild_running(session)
        assert _running_balances(session.connection()) == stored
        session.rollback()
    with engine.connect() as conn:
        unbalanced = conn.execute(
            text(
                "SELECT t.id FROM transactions t JOIN postings p ON p.transaction_id = t.id "
                "WHERE t.status IN ('pending', 'posted') "
                "GROUP BY t.id, p.currency HAVING sum(p.amount) <> 0"
            )
        ).all()
        assert unbalanced == []
        mismatched = conn.execute(
            text(
                "SELECT r.id FROM transactions r "
                "JOIN postings rp ON rp.transaction_id = r.id "
                "WHERE r.description_enc IS NOT NULL AND r.reverses_id IS NOT NULL "
                "AND r.origin = 'system' "
                "AND NOT EXISTS (SELECT 1 FROM postings op WHERE op.transaction_id = r.reverses_id "
                "AND op.account_id = rp.account_id AND op.amount = -rp.amount)"
            )
        ).all()
        assert mismatched == []


class TestOneCall:
    def test_500_posted_rows_in_one_call_each_a_correction_pair_all_audited(
        self, seeded: TestClient, db_session: Session, migrated_engine: Engine
    ) -> None:
        ids = [_row(db_session, days_ago=n % 400) for n in range(500)]
        db_session.commit()
        before = _counts(migrated_engine)
        out = _categorize(seeded, transaction_ids=ids, category=DINING)
        assert out["counts"] == {"changed": 500, "unchanged": 0, "refused": 0}
        assert out["dry_run"] is False and out["batch_id"]
        after = _counts(migrated_engine)
        # A reversal and a replacement per row, two postings each, and one
        # audit row per transaction.
        assert after["transactions"] - before["transactions"] == 1000
        assert after["postings"] - before["postings"] == 2000
        # Each correction audits as a PATCH does: the correction, and the
        # reversal's and the replacement's creation.
        assert after["audit"] - before["audit"] == 1500
        replacements = [r["id"] for r in out["results"]]
        assert len(set(replacements)) == 500 and not set(replacements) & set(ids)
        with migrated_engine.connect() as conn:
            chains = conn.execute(
                text(
                    "SELECT count(*) FROM transactions rep "
                    "JOIN transactions rev ON rev.id = rep.reverses_id "
                    "WHERE rep.id = ANY(CAST(:reps AS uuid[])) "
                    "AND rev.reverses_id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"reps": replacements, "ids": ids},
            ).scalar_one()
            assert chains == 500
            # The batch is found by its reference: every change row carries it.
            batch = conn.execute(
                text(
                    "SELECT action, count(*) FROM audit_log "
                    "WHERE kind = 'change' AND request_id = CAST(:b AS uuid) GROUP BY action"
                ),
                {"b": out["batch_id"]},
            ).all()
            assert sorted(batch) == [("transaction.correct", 500), ("transaction.create", 1000)]
        page = seeded.get(
            "/audit", params={"request_id": out["batch_id"], "kind": "change", "limit": 500}
        )
        assert page.status_code == 200, page.text
        assert len(page.json()["items"]) == 500  # one page of the batch's rows
        assert _category(seeded, replacements[0]) == DINING
        _assert_ledger_holds(migrated_engine)

    def test_a_refused_row_is_reported_and_the_rest_are_applied(
        self, seeded: TestClient, db_session: Session, migrated_engine: Engine
    ) -> None:
        posted = _row(db_session)
        pending = _row(db_session, status="pending")
        filed = _row(db_session, category=DINING)
        expected = _row(db_session, status="expected", days_ago=-5)
        corrected = _row(db_session)
        closed = _row(db_session, account=OLD_CARD)
        spare = _row(db_session)
        db_session.commit()
        split = seeded.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": UNCATEGORIZED,
                "amount": "-30.00",
                "date": today().isoformat(),
                "payee": "Example Market",
                "status": "pending",
            },
        )
        assert split.status_code == 201, split.text
        lines = [
            {"category": DINING, "amount": "-10.00"},
            {"category": GROCERIES, "amount": "-20.00"},
        ]
        resp = seeded.put(f"/transactions/{split.json()['id']}/split", json={"lines": lines})
        assert resp.status_code == 200, resp.text
        transfer = seeded.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": "50.00",
                "date": today().isoformat(),
            },
        )
        assert transfer.status_code == 201, transfer.text
        replaced = seeded.patch(f"/transactions/{corrected}", json={"category": GROCERIES})
        assert replaced.status_code == 200, replaced.text
        _close(migrated_engine, OLD_CARD)
        unknown = str(uuid.uuid4())
        rows = [
            {"transaction_id": posted, "category": DINING},
            {"transaction_id": pending, "category": GROCERIES},
            {"transaction_id": filed, "category": DINING},
            {"transaction_id": split.json()["id"], "category": DINING},
            {"transaction_id": transfer.json()["id"], "category": DINING},
            {"transaction_id": corrected, "category": DINING},
            {"transaction_id": closed, "category": DINING},
            {"transaction_id": expected, "category": DINING},
            {"transaction_id": unknown, "category": DINING},
            {"transaction_id": "not-an-id", "category": DINING},
            {"transaction_id": posted, "category": GROCERIES},
            # The same id written another way is the same row (review blocker).
            {"transaction_id": pending.upper(), "category": DINING},
            {"transaction_id": replaced.json()["id"], "category": f"[{SAVINGS}]"},
            {"transaction_id": spare, "category": "expenses.nowhere"},
        ]
        out = _categorize(seeded, rows=rows)
        by_id: dict[str, list[dict[str, Any]]] = {}
        for result in out["results"]:
            by_id.setdefault(result["transaction_id"], []).append(result)
        assert [r["transaction_id"] for r in out["results"]] == [r["transaction_id"] for r in rows]
        assert out["counts"] == {"changed": 2, "unchanged": 1, "refused": 11}

        (first, again) = by_id[posted]
        assert first["result"] == "changed" and first["category"] == DINING
        assert first["id"] != posted and _category(seeded, first["id"]) == DINING
        assert (again["result"], again["reason"]) == (
            "refused",
            "listed more than once in this call",
        )
        (in_place,) = by_id[pending]
        assert in_place["id"] == pending and _category(seeded, pending) == GROCERIES
        (twice,) = by_id[pending.upper()]
        assert (twice["result"], twice["reason"]) == (
            "refused",
            "listed more than once in this call",
        )
        assert _audit_count(migrated_engine, "transaction.update", pending) == 1
        assert [r["result"] for r in by_id[filed]] == ["unchanged"]
        reasons = {
            key: by_id[tx_id][0]["reason"]
            for key, tx_id in {
                "split": split.json()["id"],
                "transfer": transfer.json()["id"],
                "corrected": corrected,
                "closed": closed,
                "expected": expected,
                "unknown": unknown,
                "bad": "not-an-id",
            }.items()
        }
        assert "split" in reasons["split"]
        assert "transfer" in reasons["transfer"]
        assert "later row replaced" in reasons["corrected"]
        assert "closed" in reasons["closed"]
        assert "expected" in reasons["expected"]
        assert reasons["unknown"] == "no transaction has this id"
        assert reasons["bad"] == "not a transaction id"
        (target,) = by_id[replaced.json()["id"]]
        assert "transfer target" in target["reason"]
        (missing,) = by_id[spare]
        assert missing["result"] == "refused" and "nowhere" in missing["reason"]
        # The refused rows kept what they had.
        assert _category(seeded, replaced.json()["id"]) == GROCERIES
        _assert_ledger_holds(migrated_engine)

    def test_dry_run_writes_nothing_and_answers_as_the_real_call_would(
        self, seeded: TestClient, db_session: Session, migrated_engine: Engine
    ) -> None:
        ids = [_row(db_session), _row(db_session, status="pending"), _row(db_session)]
        db_session.commit()
        rows = [
            {"transaction_id": ids[0], "category": DINING},
            {"transaction_id": ids[1], "category": UNCATEGORIZED},
            {"transaction_id": ids[2], "category": "expenses.nowhere"},
        ]
        before = _counts(migrated_engine)
        dry = _categorize(seeded, rows=rows, dry_run=True)
        assert _counts(migrated_engine) == before
        assert dry["dry_run"] is True and dry["batch_id"] is None
        assert all(r["id"] is None for r in dry["results"])
        assert _category(seeded, ids[0]) == UNCATEGORIZED
        real = _categorize(seeded, rows=rows)
        assert real["counts"] == dry["counts"] == {"changed": 1, "unchanged": 1, "refused": 1}
        assert [{**r, "id": None} for r in real["results"]] == dry["results"]

    def test_the_request_names_one_form_within_the_bounds(
        self, seeded: TestClient, db_session: Session
    ) -> None:
        tx = _row(db_session)
        db_session.commit()
        for body in (
            {},
            {"transaction_ids": [tx]},
            {"rows": [{"transaction_id": tx, "category": DINING}], "category": DINING},
            {
                "rows": [{"transaction_id": tx, "category": DINING}],
                "transaction_ids": [tx],
                "category": DINING,
            },
            {"transaction_ids": [], "category": DINING},
            {"transaction_ids": [str(uuid.uuid4()) for _ in range(501)], "category": DINING},
        ):
            resp = seeded.post("/transactions/categorize", json=body)
            assert resp.status_code == 422, (body, resp.text)
        assert _category(seeded, tx) == UNCATEGORIZED

    def test_it_needs_write_scope(self, seeded: TestClient, db_session: Session) -> None:
        tx = _row(db_session)
        db_session.commit()
        token = seeded.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()["token"]
        resp = seeded.post(
            "/transactions/categorize",
            json={"transaction_ids": [tx], "category": DINING},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403, resp.text
        assert _category(seeded, tx) == UNCATEGORIZED


class TestMcp:
    def test_the_tool_answers_counts_and_the_refused_rows_only(
        self,
        seeded: TestClient,
        db_session: Session,
        live_server: LiveServer,
    ) -> None:
        ids = [_row(db_session) for _ in range(30)]
        db_session.commit()
        token = seeded.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]}).json()[
            "token"
        ]
        unknown = str(uuid.uuid4())
        unknowns = [str(uuid.uuid4()) for _ in range(60)]
        dry, out, again = _mcp_call(
            live_server.url,
            token,
            [
                (
                    "categorize_transactions",
                    {"transaction_ids": [*ids, unknown], "category": GROCERIES, "dry_run": True},
                ),
                (
                    "categorize_transactions",
                    {"transaction_ids": [*ids, unknown], "category": GROCERIES},
                ),
                (
                    "categorize_transactions",
                    {"rows": [{"transaction_id": ids[0], "category": GROCERIES}]},
                ),
            ],
        )
        assert dry["dry_run"] is True and dry["batch_id"] is None
        assert dry["counts"] == out["counts"] == {"changed": 30, "unchanged": 0, "refused": 1}
        assert set(out) == {"dry_run", "batch_id", "counts", "refused"}
        assert out["refused"] == [
            {"reason": "no transaction has this id", "count": 1, "transaction_ids": [unknown]}
        ]
        assert out["batch_id"]
        # The originals were corrected: a repeat writes nothing more.
        assert again["counts"] == {"changed": 0, "unchanged": 0, "refused": 1}
        # A retry of many refused rows stays short: grouped by reason, at
        # most 50 ids listed, every one counted.
        (retry,) = _mcp_call(
            live_server.url,
            token,
            [
                (
                    "categorize_transactions",
                    {"transaction_ids": [*ids, *unknowns], "category": GROCERIES},
                )
            ],
        )
        assert retry["counts"] == {"changed": 0, "unchanged": 0, "refused": 90}
        assert [(g["reason"], g["count"], len(g["transaction_ids"])) for g in retry["refused"]] == [
            ("a later row replaced this one: use the transaction as it is now", 30, 30),
            ("no transaction has this id", 60, 20),
        ]
        # The ids not listed are counted, and the answer says how to see them.
        assert retry["refused_unlisted"] == 40
        assert "dry_run" in retry["hint"]
        assert "refused_unlisted" not in out and "hint" not in out


# --------------------------------------------------------------------------
# Ledger invariants for any batch
# --------------------------------------------------------------------------

# A row's shape: (status, starting category, is it on the closed account).
_SHAPES = st.tuples(
    st.sampled_from(["posted", "pending"]),
    st.sampled_from(CATEGORIES),
    st.booleans(),
)
# Per row: its shape and the category asked for (None: an unknown id).
_PLANS = st.lists(
    st.tuples(_SHAPES, st.one_of(st.none(), st.sampled_from(CATEGORIES))),
    min_size=1,
    max_size=12,
)


class TestInvariants:
    @settings(
        max_examples=25,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    @given(plan=_PLANS, dry_run=st.booleans())
    def test_any_batch_keeps_the_ledger_whole(
        self,
        seeded: TestClient,
        db_session: Session,
        migrated_engine: Engine,
        plan: list[tuple[tuple[str, str, bool], str | None]],
        dry_run: bool,
    ) -> None:
        """Rows accumulate across examples (the closed account stays open
        until each example's rows exist, then closes): whatever the mix, a
        changed posted row has exactly one reversal and one replacement with
        the new category, a pending row changes in place, unchanged and
        refused rows keep everything, one audit row per change, postings
        balance, and a dry run writes nothing."""
        _close(migrated_engine, OLD_CARD, closed=False)
        rows: list[dict[str, str]] = []
        shapes: dict[str, tuple[str, str, bool]] = {}
        for (status, start, on_closed), wanted in plan:
            tx_id = _row(
                db_session,
                status=status,
                category=start,
                account=OLD_CARD if on_closed else CHECKING,
            )
            shapes[tx_id] = (status, start, on_closed)
            if wanted is None:
                rows.append({"transaction_id": str(uuid.uuid4()), "category": DINING})
            else:
                rows.append({"transaction_id": tx_id, "category": wanted})
        db_session.commit()
        _close(migrated_engine, OLD_CARD)
        before = _counts(migrated_engine)
        out = _categorize(seeded, rows=rows, dry_run=dry_run)
        after = _counts(migrated_engine)
        changed = [r for r in out["results"] if r["result"] == "changed"]
        assert sum(out["counts"].values()) == len(rows)
        if dry_run:
            assert after == before
            return
        posted_changes = [r for r in changed if shapes[r["transaction_id"]][0] == "posted"]
        assert after["transactions"] - before["transactions"] == 2 * len(posted_changes)
        assert after["postings"] - before["postings"] == 4 * len(posted_changes)
        # As one edit at a time: a posted row's correction and its two new
        # rows, a pending row's update.
        assert after["audit"] - before["audit"] == 2 * len(posted_changes) + len(changed)
        for row, result in zip(rows, out["results"], strict=True):
            tx_id = row["transaction_id"]
            if tx_id not in shapes:
                assert result["result"] == "refused"
                continue
            status, start, on_closed = shapes[tx_id]
            if on_closed:
                assert result["result"] == "refused" and "closed" in result["reason"]
            elif start == row["category"]:
                assert result["result"] == "unchanged"
            else:
                assert result["result"] == "changed"
                assert (result["id"] == tx_id) is (status == "pending")
                assert _category(seeded, result["id"]) == row["category"]
            if result["result"] != "changed":
                assert _category(seeded, tx_id) == start
        _assert_ledger_holds(migrated_engine)


def test_the_service_refuses_an_empty_or_oversized_call(db_session: Session) -> None:
    from purser.ledger import LedgerError

    with pytest.raises(LedgerError, match="at least one"):
        categorize.set_categories(db_session, rows=[], token=None)  # type: ignore[arg-type]
    with pytest.raises(LedgerError, match="at most 500"):
        categorize.set_categories(
            db_session,
            rows=[(str(uuid.uuid4()), DINING)] * 501,
            token=None,  # type: ignore[arg-type]
        )
