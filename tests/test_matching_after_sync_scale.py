"""Opt-in measurement: the matching job on a years-long ledger (#1079 part 5).

RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_matching_after_sync_scale.py -s

Decision 189 runs ``matching.run_matching_job`` after every scheduled sync,
which can be hourly, and decision 237 before the answer of every sync a
person or an agent starts, so its cost on a years-long ledger is worth knowing.
The fixture is synthetic: ten
bank accounts with five years of imported history (about 36,000 rows),
sixty monthly schedules, and one fresh bank row for each of today's
occurrences. Timings are evidence, not a wall-clock pass/fail threshold.
Measured 2026-12-03 on a 16-core desktop: 36,680 rows, 120 open expected,
first pass 9.6 s, later passes 7.9 s (11,130 rows: 4.4 s): it grows with the
history, and stays seconds a sync. Measured 2026-12-07 (#1203) with four
accounts, three years and 36 schedules (8,868 rows), on a 16-core box busy
with four other suites: first pass 8.6 s, later passes 7.8 s; of each pass
about 3.6 s matching, 2.1 s the transfer auto-link sweep and 2.1 s the
transfer candidate cards.
"""

import os
import statistics
import time
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from purser import ledger, matching, schedules
from purser.core import ledger as core
from tests.conftest import today

ACCOUNTS = 10
DAYS = 365 * 5
ROWS_PER_DAY = 2  # on each account
SCHEDULES = 60
SAMPLES = 3


@pytest.mark.skipif(not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="opt-in measurement")
def test_the_matching_job_on_five_years_of_history(clean_db: None, db_session: Session) -> None:
    accounts = [
        ledger.create_account(
            db_session,
            name=f"Synthetic checking {i}",
            type_="checking",
            path=f"assets.bench_{i}",
            actor_token_id=None,
        )
        for i in range(ACCOUNTS)
    ]
    category = ledger.create_account(
        db_session,
        name="Bench bills",
        type_="category_expense",
        path="expenses.bench_bills",
        actor_token_id=None,
    )
    db_session.flush()
    for i, account in enumerate(accounts):
        db_session.execute(
            text(
                """
                WITH t AS (
                  INSERT INTO transactions (id, date, status, origin, content_hash)
                  SELECT gen_random_uuid(), CAST(:today AS date) - 3 - (g % :days), 'posted',
                         'import', md5(g::text || :salt)
                  FROM generate_series(1, :n) g RETURNING id)
                INSERT INTO postings (transaction_id, account_id, amount, currency)
                SELECT id, :acct, -10, 'USD' FROM t UNION ALL SELECT id, :cat, 10, 'USD' FROM t
                """
            ),
            {
                "today": today(),
                "days": DAYS,
                "n": DAYS * ROWS_PER_DAY,
                "salt": f"bench{i}",
                "acct": account.id,
                "cat": category.id,
            },
        )
    # The balance check at commit reads each row's postings: without fresh
    # statistics it reads the whole table for every row.
    db_session.execute(text("ANALYZE transactions, postings"))
    for i in range(SCHEDULES):
        account = accounts[i % ACCOUNTS]
        schedules.create_schedule(
            db_session,
            account_ref=str(account.path),
            rrule="FREQ=MONTHLY",
            dtstart=today() - timedelta(days=365),
            amount_type="fixed",
            amount=Decimal(f"-{100 + i}.00"),
            token=None,
            payee_name=f"Synthetic Biller {i}",
            category_path=str(category.path),
        )
        ledger.create_flat_transaction(
            db_session,
            account_ref=str(account.path),
            category_ref=str(category.path),
            amount=Decimal(f"-{100 + i}.00"),
            date=today(),
            payee_name=f"SYNTHETIC BILLER {i}",
            description="SYNTHETIC FEED ROW",
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
            content_hash=f"bench-feed-{i}",
        )
    entries = []
    for i in range(0, ACCOUNTS, 2):
        source, destination = accounts[i : i + 2]
        amount = Decimal(1000 + i)
        debit, credit = (
            ledger.create_flat_transaction(
                db_session,
                account_ref=str(account.id),
                category_ref=str(category.path),
                amount=leg,
                date=today(),
                description="Synthetic transfer receipt",
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=f"bench-transfer-{account.id}",
            )
            for account, leg in ((source, -amount), (destination, amount))
        )
        matching._confirm_transfer_pair(db_session, outgoing=debit, incoming=credit, token=None)
        entries.append(
            ledger.create_transfer(
                db_session,
                from_account_ref=str(source.id),
                to_account_ref=str(destination.id),
                amount=amount,
                date=today(),
                requested_status=core.Status.PENDING,
                origin=core.Origin.HUMAN,
                token=None,
            ).id
        )
    db_session.commit()
    total = db_session.execute(text("SELECT count(*) FROM transactions")).scalar_one()
    open_expected = db_session.execute(
        text("SELECT count(*) FROM transactions WHERE status = 'expected'")
    ).scalar_one()

    timings = []
    queries = []
    count = 0

    def record_query(*_: object) -> None:
        nonlocal count
        count += 1

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", record_query)
    try:
        for _ in range(SAMPLES):
            count = 0
            began = time.perf_counter()
            matching.run_matching_job()
            timings.append((time.perf_counter() - began) * 1000)
            queries.append(count)
    finally:
        event.remove(engine, "before_cursor_execute", record_query)
    settled = db_session.execute(
        text("SELECT count(*) FROM matches WHERE state IN ('confirmed', 'proposed')")
    ).scalar_one()
    print(
        f"\nrows={total} open_expected={open_expected} pending_transfers={len(entries)} "
        f"matched_or_proposed={settled} queries_by_pass={queries} "
        f"first_ms={timings[0]:.0f} later_median_ms={statistics.median(timings[1:]):.0f}"
    )
    assert settled > 0
    assert db_session.execute(
        text("SELECT count(*) FROM matches WHERE expected_id = ANY(:ids) AND state = 'confirmed'"),
        {"ids": entries},
    ).scalar_one() == len(entries)
