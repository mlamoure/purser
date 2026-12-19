"""The register's status views select the same rows after #1434's rewrite.

The default view (pending, posted and Not cleared) added the actual hand
entries through a correlated count of each row's legs; it now adds the open
ones only (the pending ones are listed already), and Not cleared alone relies
on its waiting set, which lists every actual hand entry. Every view, from
every account and across accounts, is compared with the read before the
change on a synthetic ledger with hand entries (open, pending, posted, dated
ahead), bank rows, transfers and corrections. Synthetic data only.
"""

from datetime import date as date_type
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import and_, not_, or_, select
from sqlalchemy.orm import Session

from purser import db, hand_entries
from purser.db import id_in
from purser.ledger import tx_read
from purser.ledger.tx_read import (
    HAND_ENTERED,
    UNMATCHED,
    UPCOMING,
    VIEW_STATUSES,
    _actual_hand_entry_clause,
    _register_account,
    register_waiting,
)
from purser.models import Account, Transaction
from tests.conftest import today
from tests.register_scale_seed import seed

VIEWS = [
    ["pending", "posted", "unmatched"],
    ["unmatched"],
    ["pending", "unmatched"],
    ["posted", "unmatched"],
    ["upcoming"],
    ["hand_entered"],
    ["pending", "posted"],
    ["expected", "unmatched"],
    ["pending", "posted", "unmatched", "void"],
    ["pending", "posted", "unmatched", "upcoming"],
]


def _status_clause_before(
    session: Session, statuses: list[str] | None, perspective: Account | None, *, today: date_type
) -> Any:
    """``tx_read._status_clause`` before #1434, verbatim."""
    wanted = set(statuses or ["pending", "posted"])
    stored = wanted - VIEW_STATUSES
    clauses: list[Any] = [Transaction.status.in_(sorted(stored))]
    if "expected" not in stored:
        if HAND_ENTERED in wanted:
            clauses.append(hand_entries.hand_entry_clause())
        elif UNMATCHED in wanted:
            clauses.append(_actual_hand_entry_clause(today))
        if UPCOMING in wanted:
            clauses.append(
                and_(
                    Transaction.status == "expected",
                    Transaction.superseded_by.is_(None),
                    not_(_actual_hand_entry_clause(today)),
                )
            )
    if UPCOMING in wanted:
        clauses.append(
            and_(Transaction.status.in_(("pending", "posted")), Transaction.date > today)
        )
    if UNMATCHED in wanted and not {"pending", "posted"} <= stored:
        from purser import clearing
        from purser.feed.snapshot import register_basis

        account = _register_account(perspective)
        scope = (
            [account]
            if account is not None
            else list(
                session.scalars(
                    select(Account).where(
                        Account.connection_id.is_not(None),
                        Account.external_id.is_not(None),
                        Account.closed_at.is_(None),
                    )
                )
            )
        )
        synced = [a for a in scope if clearing.synced_account(a)]
        sides = clearing.balance_sides(session, synced, today)
        waiting, _ = register_waiting(session, today, account)
        pending_accounts = {
            account_id for (_, account_id), side in sides.items() if side.mark.status == "pending"
        }
        bases = {
            a.id: register_basis(session, a, today, sides)
            for a in synced
            if a.id in pending_accounts
        }
        waiting.update(
            row_id
            for (row_id, account_id), side in sides.items()
            if side.in_not_cleared(bases.get(account_id, "pending_inclusive"))
        )
        if waiting:
            clauses.append(id_in(Transaction.id, waiting))
    return clauses[0] if len(clauses) == 1 else or_(*clauses)


def _ids(client: TestClient, params: dict[str, Any]) -> list[str]:
    response = client.get("/transactions", params={**params, "limit": 200})
    assert response.status_code == 200, response.text
    body = response.json()
    rows = [row["id"] for row in body["items"]]
    assert body["total"] >= len(rows)
    return [str(body["total"]), *rows]


@pytest.mark.timeout(600)  # the seed writes five years of fetches
def test_every_view_selects_the_rows_it_did(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with db.get_sessionmaker()() as session:
        seeded = seed(session, big=2_000, mid=1_000, others=3, small=60, fetches_per_day=1)
        big, mid = seeded.big.path, seeded.mid.path
        accounts = [str(a) for a in session.scalars(select(Account.path))]
    # Hand entries of every kind on a fed account: open, pending, posted and
    # dated after the ledger day.
    for status, days in (("expected", 0), ("pending", -2), ("posted", -3), ("expected", 4)):
        response = admin_client.post(
            "/transactions",
            json={
                "account": big,
                "category": "expenses.bench_spending",
                "amount": "-12.34",
                "date": (today() + timedelta(days=days)).isoformat(),
                "status": status,
            },
        )
        assert response.status_code == 201, response.text

    def read_all() -> dict[tuple[str, str], list[str]]:
        return {
            (account, ",".join(view)): _ids(
                admin_client, {"status": view, **({"account": account} if account else {})}
            )
            for account in ["", big, mid, "expenses.bench_spending", *accounts[:6]]
            for view in VIEWS
        }

    after = read_all()
    monkeypatch.setattr(tx_read, "_status_clause", _status_clause_before)
    before = read_all()
    assert after == before
    assert any(len(ids) > 1 for ids in after.values())
