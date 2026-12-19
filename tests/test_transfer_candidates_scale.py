"""Opt-in measurement: the transfer candidate list on a 50,000-row ledger (#1431).

RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_transfer_candidates_scale.py -s

``GET /matching/transfer-candidates`` is what a register reads when it
mounts, and ``/live`` re-runs it after every ledger write while a register
is open, so its cost on a years-long ledger is worth knowing. The fixture is
synthetic: thirty bank accounts, one of them with 8,000 rows, five years of
imported history (about 50,000 rows): spending at about 20,000 distinct
amounts, round-number deposits, transfers at a hundred round amounts between
neighbouring accounts (most of them already linked, 500 left as two
one-sided rows), so the pairing has the competition for a counterpart a real
ledger gives it. Timings are evidence, not a wall-clock pass/fail threshold.
"""

import os
import statistics
import time
import uuid
from collections.abc import Callable

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from purser import ledger, matching, transfers
from purser.models import Account
from tests.conftest import today

ACCOUNTS = 30
BIG_ACCOUNT_ROWS = 8_000
ROWS_PER_ACCOUNT = 1_500
DAYS = 365 * 5
# Of every 20 rows on an account: 17 spends, one deposit, two transfer legs.
OPEN_TRANSFERS = 500
SAMPLES = 3


def seed(session: Session, *, big: int, per_account: int, open_transfers: int) -> list[Account]:
    """The synthetic ledger above, written in bulk. Amounts are exact cents
    derived from the row number, so every run builds the same ledger."""
    accounts = [
        ledger.create_account(
            session,
            name=f"Synthetic account {i}",
            type_="checking",
            path=f"assets.bench_{i}",
            actor_token_id=None,
        )
        for i in range(ACCOUNTS)
    ]
    category = ledger.create_account(
        session,
        name="Bench spending",
        type_="category_expense",
        path="expenses.bench_spending",
        actor_token_id=None,
    )
    session.flush()
    one_sided = text(
        """
        WITH g AS (
          SELECT g, CAST(:today AS date) - 1 - (g * 37 % :days) AS day,
                 CASE WHEN g % 20 = 17 THEN ((g * 31 % 300) + 1) * 10.00
                      ELSE -(((g * 7919 + :salt_n) % 20000) + 100) / 100.0 END AS amount
          FROM generate_series(1, :n) g WHERE g % 20 < 18),
        t AS (
          INSERT INTO transactions (id, date, status, origin, content_hash)
          SELECT gen_random_uuid(), day, 'posted', 'import', md5(g::text || :salt)
          FROM g RETURNING id, content_hash)
        INSERT INTO postings (transaction_id, account_id, amount, currency)
        SELECT t.id, :acct, g.amount, 'USD'
          FROM t JOIN g ON t.content_hash = md5(g.g::text || :salt)
        UNION ALL
        SELECT t.id, :cat, -g.amount, 'USD'
          FROM t JOIN g ON t.content_hash = md5(g.g::text || :salt)
        """
    )
    for i, account in enumerate(accounts):
        session.execute(
            one_sided,
            {
                "today": today(),
                "days": DAYS,
                "n": big if i == 0 else per_account,
                "salt": f"bench{i}",
                "salt_n": i * 104729,
                "acct": account.id,
                "cat": category.id,
            },
        )
    # Transfers to the next account at a hundred round amounts: the linked
    # ones as one transaction with two real legs, the open ones as two
    # one-sided import rows up to three days apart.
    transfers = (big + per_account * (ACCOUNTS - 1)) // 20
    session.execute(
        text(
            """
            WITH g AS (
              SELECT g, ((g * 13 % 100) + 1) * 25.00 AS amount,
                     CAST(:today AS date) - 4 - (g * 41 % :days) AS day,
                     (g % :accounts) AS src
              FROM generate_series(1, :n) g),
            t AS (
              INSERT INTO transactions (id, date, status, origin, content_hash)
              SELECT gen_random_uuid(), day, 'posted', 'import', md5(g::text || 'link')
              FROM g WHERE g > :open RETURNING id, content_hash)
            INSERT INTO postings (transaction_id, account_id, amount, currency)
            SELECT t.id, (:ids)[g.src + 1], -g.amount, 'USD'
              FROM t JOIN g ON t.content_hash = md5(g.g::text || 'link')
            UNION ALL
            SELECT t.id, (:ids)[(g.src + 1) % :accounts + 1], g.amount, 'USD'
              FROM t JOIN g ON t.content_hash = md5(g.g::text || 'link')
            """
        ),
        {
            "today": today(),
            "days": DAYS,
            "n": transfers,
            "open": open_transfers,
            "accounts": ACCOUNTS,
            "ids": [a.id for a in accounts],
        },
    )
    for side, sign, shift, offset in (("out", -1, 0, 0), ("in", 1, 1, "g % 4")):
        session.execute(
            text(
                f"""
                WITH g AS (
                  SELECT g, ((g * 13 % 100) + 1) * 25.00 AS amount,
                         CAST(:today AS date) - 8 - (g * 41 % :days) + {offset} AS day,
                         (g % :accounts) AS src
                  FROM generate_series(1, :open) g),
                t AS (
                  INSERT INTO transactions (id, date, status, origin, content_hash)
                  SELECT gen_random_uuid(), day, 'posted', 'import', md5(g::text || :salt)
                  FROM g RETURNING id, content_hash)
                INSERT INTO postings (transaction_id, account_id, amount, currency)
                SELECT t.id, (:ids)[(g.src + {shift}) % :accounts + 1], {sign} * g.amount, 'USD'
                  FROM t JOIN g ON t.content_hash = md5(g.g::text || :salt)
                UNION ALL
                SELECT t.id, :cat, {-sign} * g.amount, 'USD'
                  FROM t JOIN g ON t.content_hash = md5(g.g::text || :salt)
                """
            ),
            {
                "today": today(),
                "days": DAYS,
                "open": open_transfers,
                "accounts": ACCOUNTS,
                "ids": [a.id for a in accounts],
                "salt": f"open-{side}",
                "cat": category.id,
            },
        )
    # The zero-sum constraint triggers run at commit, one per row; planned
    # on the statistics of the empty tables they scan the whole table each
    # (minutes). Fresh statistics give them the index.
    session.execute(text("ANALYZE transactions"))
    session.execute(text("ANALYZE postings"))
    session.commit()
    return accounts


def median_ms(fn: Callable[[], object]) -> float:
    timings = []
    for _ in range(SAMPLES):
        began = time.perf_counter()
        fn()
        timings.append((time.perf_counter() - began) * 1000)
    return statistics.median(timings)


@pytest.mark.skipif(not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="opt-in measurement")
def test_transfer_candidates_on_fifty_thousand_rows(clean_db: None, db_session: Session) -> None:
    accounts = seed(
        db_session,
        big=BIG_ACCOUNT_ROWS,
        per_account=ROWS_PER_ACCOUNT,
        open_transfers=OPEN_TRANSFERS,
    )
    total = db_session.execute(text("SELECT count(*) FROM transactions")).scalar_one()

    def read(
        *, account_id: uuid.UUID | None = None, lookback_days: int | None = None
    ) -> Callable[[], object]:
        def run() -> object:
            try:
                return matching.list_transfer_candidates(
                    db_session, account_id=account_id, lookback_days=lookback_days
                )
            finally:
                db_session.rollback()

        return run

    whole = read()()
    big: uuid.UUID = accounts[0].id
    small: uuid.UUID = accounts[ACCOUNTS // 2].id
    print(f"\nrows={total} candidates={len(whole)}")
    print(f"whole_ms={median_ms(read()):.0f}")
    print(f"lookback_30_ms={median_ms(read(lookback_days=30)):.0f}")
    print(f"big_account_ms={median_ms(read(account_id=big)):.0f}")
    print(f"small_account_ms={median_ms(read(account_id=small)):.0f}")
    print(f"big_account_lookback_30_ms={median_ms(read(account_id=big, lookback_days=30)):.0f}")
    print(f"unnarrowed_pairing_ms={median_ms(lambda: transfers.candidate_pairs(db_session)):.0f}")
    assert whole
