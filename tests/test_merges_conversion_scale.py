"""The conversion of split backing scales with the lines it converts
(review of PR #1049, SHOULD 3b). Each line converts in its own savepoint,
and SQLAlchemy runs ``before_commit`` for a savepoint's release too, so the
running balances were re-derived from the earliest line's date once per
line: quadratic in practice (50 lines took 15.5 s and 150 lines 108 s on a
~30k-row ledger; after the fix 7.9 s and 23 s). The batch now recomputes
once, at its end, and leaves nothing stale."""

from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from purser import balances, merges
from tests.conftest import today
from tests.test_migration_merges import Ledger

D = Decimal
LINES = 30


def test_one_running_balance_recompute_for_the_whole_conversion(
    clean_db: None, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = Ledger(db_session)
    # Background history on checking, by SQL: what a years-long ledger holds.
    db_session.execute(
        text(
            """
            WITH t AS (
              INSERT INTO transactions (id, date, status, origin, content_hash)
              SELECT gen_random_uuid(), CAST(:today AS date) - (g % 1500), 'posted', 'import',
                     md5(g::text || 'scale')
              FROM generate_series(1, 3000) g RETURNING id)
            INSERT INTO postings (transaction_id, account_id, amount, currency)
            SELECT id, :acct, 10, 'USD' FROM t UNION ALL SELECT id, :cat, -10, 'USD' FROM t
            """
        ),
        {"today": today(), "acct": book.checking.id, "cat": book.misc.id},
    )
    for i in range(LINES):
        row = book.row(book.plan, "100.00", 10 + i * 7)
        book.backed_split("700.00", 18 + i * 7, [(book.plan, "-100.00", [row])])
    db_session.flush()
    balances.recompute_running(db_session)

    calls: list[object] = []
    original = balances._recompute

    def counted(session: Session, from_date: object) -> None:
        calls.append(from_date)
        original(session, from_date)

    monkeypatch.setattr(balances, "_recompute", counted)
    report = merges.convert_backing(db_session)
    monkeypatch.setattr(balances, "_recompute", original)

    assert report.converted == LINES and report.kept == []
    assert len(calls) == 1  # once for the batch, not once per line's savepoint
    dirty = db_session.execute(text("SELECT running_dirty_from FROM balance_watermark")).scalar()
    assert dirty is None
    assert balances.balance_asof(db_session, book.plan.id, today()) == D("3000.00")
