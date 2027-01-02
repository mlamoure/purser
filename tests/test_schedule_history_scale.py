"""One schedule's summary reads linked history in a large ledger (#1847)."""

import statistics
from collections.abc import Callable
from time import perf_counter
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, text

import purser.db
from purser import schedules
from purser.api.schedules import _detail
from tests.conftest import today
from tests.test_schedule_changes import _schedule


def test_schedule_history_read_at_scale(admin_client: TestClient, migrated_engine: Engine) -> None:
    schedule_id = UUID(_schedule(admin_client)["id"])
    with migrated_engine.begin() as conn:
        conn.execute(
            text("""
            CREATE TEMP TABLE schedule_history_sample ON COMMIT DROP AS
            SELECT i, gen_random_uuid() AS payment, gen_random_uuid() AS occurrence
            FROM generate_series(1, 99500) AS i
        """)
        )
        account = conn.execute(
            text("SELECT id FROM accounts WHERE path = 'assets.example'")
        ).scalar_one()
        category = conn.execute(
            text("SELECT id FROM accounts WHERE path = 'expenses.uncategorized'")
        ).scalar_one()
        seed = {"day": today(), "schedule": schedule_id, "account": account, "category": category}
        conn.execute(
            text("""
            INSERT INTO transactions (id, date, status, origin)
            SELECT payment, CAST(:day AS date) - (i % 10000), 'posted', 'import'
            FROM schedule_history_sample
        """),
            seed,
        )
        conn.execute(
            text("""
            INSERT INTO transactions (id, date, status, origin, schedule_id, occurrence_date)
            SELECT occurrence, CAST(:day AS date) - i + 1, 'void', 'system', :schedule,
                   CAST(:day AS date) - i - (i % 5)
            FROM schedule_history_sample WHERE i <= 500
        """),
            seed,
        )
        conn.execute(
            text("""
            INSERT INTO postings (transaction_id, account_id, amount)
            SELECT payment, :account, -30 - i % 23 FROM schedule_history_sample
            UNION ALL SELECT payment, :category, 30 + i % 23 FROM schedule_history_sample
            UNION ALL SELECT occurrence, :account, -40 FROM schedule_history_sample WHERE i <= 500
            UNION ALL SELECT occurrence, :category, 40 FROM schedule_history_sample WHERE i <= 500
        """),
            seed,
        )
        conn.execute(
            text("""
            INSERT INTO matches (expected_id, posted_id, score, state)
            SELECT occurrence, payment, 1, 'confirmed' FROM schedule_history_sample WHERE i <= 500
        """)
        )
        conn.execute(text("ANALYZE transactions"))
        conn.execute(text("ANALYZE postings"))
        conn.execute(text("ANALYZE matches"))

    statements: list[tuple[str, Any]] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        statements.append((statement, parameters))

    # The engine the reads use: a test that ran earlier may have replaced the
    # one the session-wide fixture holds (test_migration_merges.py does, #1863).
    engine = purser.db.get_engine()
    event.listen(engine, "before_cursor_execute", record)

    def measure(label: str, read: Callable[[], Any]) -> tuple[Any, int]:
        measurements = []
        counts = []
        for _ in range(12):
            statements.clear()
            started = perf_counter()
            result = read()
            measurements.append((perf_counter() - started) * 1_000)
            counts.append(len(statements))
        median = statistics.median(measurements[2:])
        tail = statistics.quantiles(measurements[2:], n=20, method="inclusive")[18]
        print(
            f"{label}: median {median:.1f} ms, p95 {tail:.1f} ms, "
            f"queries {min(counts)}-{max(counts)}"
        )
        return result, counts[-1]

    def detail_before() -> Any:
        with purser.db.get_sessionmaker()() as session:
            return _detail(session, schedules.get_schedule(session, schedule_id)).model_dump(
                mode="json"
            )

    def detail_after() -> Any:
        with purser.db.get_sessionmaker()() as session:
            rule = schedules.get_schedule(session, schedule_id)
            return _detail(session, rule).model_dump(mode="json"), schedules.payment_history(
                session, rule
            )

    def history_only() -> Any:
        with purser.db.get_sessionmaker()() as session:
            return schedules.payment_history(session, schedules.get_schedule(session, schedule_id))

    try:
        listed, _ = measure("REST schedule list", lambda: admin_client.get("/schedules").json())
        assert all("history" not in row for row in listed)
        _, old_queries = measure("Schedule detail before history (handler data)", detail_before)
        _, new_queries = measure("Schedule detail with history (handler data)", detail_after)
        history, queries = measure("History alone (MCP handler data)", history_only)
        history_select = next((sql, args) for sql, args in statements if "FROM matches JOIN" in sql)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    with migrated_engine.connect() as conn:
        plan = conn.exec_driver_sql(
            "EXPLAIN (ANALYZE, BUFFERS) " + history_select[0], history_select[1]
        )
        print("\n".join(row[0] for row in plan))
    assert history["matched_count"] == 500
    assert history["gap_days"] == {"min": 1, "median": 1, "max": 1}
    assert history["from_planned_days"] == {"min": 0, "median": 2, "max": 4}
    assert queries <= 10
    assert new_queries - old_queries <= 9
