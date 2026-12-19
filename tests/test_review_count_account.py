# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""One register's needs-review set is built for its account alone (#1433).

``GET /transactions?account=X&needs_review=true`` (the register's Needs
review count and filter) and an account's review batch used to build the
whole ledger's set and filter it by account afterwards. The predicate now
takes the account (``review.flagged_rows(account_id=…)``); a row's answer
depends on its own lineage walk alone, so every account's narrowed set is
the whole ledger's set filtered by that account. Synthetic data only.
"""

import uuid
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import review
from purser.models import Account, Posting
from tests.test_review import (
    _adjustment,
    _correct,
    _feed_row,
    _file_row,
    _manual,
    seeded,  # noqa: F401 (fixture re-export)
)

REGISTER = ["pending", "posted"]


def _account_ids(session: Session) -> dict[str, uuid.UUID]:
    return {
        str(path): account_id
        for account_id, path in session.execute(select(Account.id, Account.path))
    }


def _whole_ledger(session: Session, account_id: uuid.UUID) -> dict[uuid.UUID, str]:
    """The reference: the whole ledger's set, then filtered by the account."""
    on_account = set(
        session.scalars(select(Posting.transaction_id).where(Posting.account_id == account_id))
    )
    return {
        tx_id: reason
        for tx_id, reason in session.execute(review.flagged_rows()).all()
        if tx_id in on_account
    }


def _register(client: TestClient, path: str, **params: Any) -> set[str]:
    response = client.get(
        "/transactions",
        params={"account": path, "status": REGISTER, "limit": 200, **params},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == len(body["items"])
    return {str(row["id"]) for row in body["items"]}


def _assert_every_account_agrees(client: TestClient, session: Session) -> int:
    session.expire_all()
    flagged_somewhere = 0
    for path, account_id in _account_ids(session).items():
        want = _whole_ledger(session, account_id)
        narrowed = dict(session.execute(review.flagged_rows(account_id=account_id)).all())
        assert narrowed == want, path
        flagged_somewhere += bool(want)
        # The register's reads (the outward ids are the stable ids).
        rows = _register(client, path)
        flagged = _register(client, path, needs_review=True)
        others = _register(client, path, needs_review=False)
        assert flagged | others == rows and flagged.isdisjoint(others), path
        assert len(flagged) == len(want), path
        assert _register(client, path, q="is:needs-review") == flagged, path
        batch = client.get("/transactions/review-batch", params={"account": path, "limit": 25})
        assert batch.status_code == 200, batch.text
        assert batch.json()["total"] == len(want), path
        assert {r["id"] for r in batch.json()["rows"]} == flagged, path
    return flagged_somewhere


def test_each_account_s_set_is_the_whole_ledger_s_on_that_account(
    seeded: dict[str, str], admin_client: TestClient, db_session: Session
) -> None:
    # Bank rows with no category, on two accounts, posted and pending.
    _feed_row(db_session)
    _feed_row(db_session, status="pending")
    _feed_row(db_session, account="assets.savings", amount="40.00", category="income.uncategorized")
    # Corrected bank rows: one still uncategorized (flagged through its
    # lineage), one categorized (not).
    _correct(db_session, _feed_row(db_session, amount="-7.00"), "expenses.uncategorized")
    _correct(db_session, _feed_row(db_session, amount="-8.00"), "expenses.dining")
    # Rows with no category that need no review: a file import's, a person's.
    _file_row(db_session)
    db_session.commit()
    _manual(admin_client)
    # A bank row split across a category, an uncategorized line and a line
    # on another account.
    split_from = _feed_row(db_session, category="expenses.dining", amount="-90.00")
    db_session.commit()
    response = admin_client.put(
        f"/transactions/{split_from}/split",
        json={
            "lines": [
                {"category": "expenses.dining", "amount": "-30.00"},
                {"category": "expenses.uncategorized", "amount": "-20.00"},
                {"category": "[assets.savings]", "amount": "-40.00"},
            ]
        },
    )
    assert response.status_code == 200, response.text
    # Reconciliation adjustments: one nobody accepted, one accepted.
    _adjustment(admin_client, seeded)
    accepted = _adjustment(admin_client, seeded, balance="140.00")
    response = admin_client.post(f"/transactions/{accepted}/accept-adjustment")
    assert response.status_code == 200, response.text

    assert _assert_every_account_agrees(admin_client, db_session) >= 3

    # With the review of bank rows switched off only the adjustment is left.
    response = admin_client.put("/config", json={"review_uncategorized": False})
    assert response.status_code == 200, response.text
    assert _assert_every_account_agrees(admin_client, db_session) >= 1


def test_purser_s_connections_run_without_jit(migrated_engine: Any) -> None:
    """``db.get_engine`` turns JIT off on each new connection (#1433), and a
    rollback (the pool's reset) keeps it off."""
    from sqlalchemy import text

    from purser import db

    for _ in range(2):
        with db.get_sessionmaker()() as session:
            assert session.execute(text("SHOW jit")).scalar_one() == "off"
            session.rollback()
            assert session.execute(text("SHOW jit")).scalar_one() == "off"
