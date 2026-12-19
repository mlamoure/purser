"""Opt-in measurement: ``/live`` on a years-long ledger (#1331).

RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_live_scale.py -s

The fixture is synthetic: ten bank accounts with five years of imported
history (about 36,500 rows) and thirty monthly schedules. Two browser tabs of
one person subscribe to what the Overview, the Transactions register and the
agent group read (one balance series per account). It times the first
snapshots, then a single write and a burst of writes: how long until the
updates arrive and how many re-runs the hub made. Timings are evidence, not a
wall-clock pass/fail threshold; the re-run counts are asserted.
Measured 2026-12-13 on a 16-core desktop shared with other suites (36,500
rows, 22 subscriptions per tab, two tabs): first snapshots 1.1 s for all 22;
one write to its updates 0.40 s (0.3 s of it the coalescing window) with 19
re-runs, one per ledger-topic subscription key, not doubled by the second
tab; ten writes over 1.6 s caused 76 re-runs (four bursts).
"""

import os
import time
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from purser import ledger, schedules
from purser.api.app import create_app
from purser.live import hub as live_hub
from tests.conftest import today
from tests.test_agent_ui_live import _bearer, _browser, _token

ACCOUNTS = 10
DAYS = 365 * 5
ROWS_PER_DAY = 2
SCHEDULES = 30


def _seed(session: Session) -> list[str]:
    accounts = [
        ledger.create_account(
            session,
            name=f"Synthetic checking {i}",
            type_="checking",
            path=f"assets.bench_{i}",
            actor_token_id=None,
        )
        for i in range(ACCOUNTS)
    ]
    category = ledger.create_account(
        session,
        name="Bench bills",
        type_="category_expense",
        path="expenses.bench_bills",
        actor_token_id=None,
    )
    session.flush()
    # The synthetic rows are balanced by construction. Checking each one's
    # zero sum at commit takes minutes at this size and measures nothing here.
    for table, trigger in (
        ("postings", "postings_zero_sum"),
        ("transactions", "transactions_zero_sum"),
    ):
        session.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER {trigger}"))
    for i, account in enumerate(accounts):
        session.execute(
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
    for table, trigger in (
        ("postings", "postings_zero_sum"),
        ("transactions", "transactions_zero_sum"),
    ):
        session.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER {trigger}"))
    for i in range(SCHEDULES):
        schedules.create_schedule(
            session,
            account_ref=str(accounts[i % ACCOUNTS].path),
            rrule="FREQ=MONTHLY",
            dtstart=today() - timedelta(days=365),
            amount_type="fixed",
            amount=Decimal(f"-{100 + i}.00"),
            token=None,
            payee_name=f"Synthetic Biller {i}",
            category_path=str(category.path),
        )
    session.commit()
    return [str(account.id) for account in accounts]


def _drain(socket: Any, ids: set[str], kinds: tuple[str, ...]) -> None:
    waiting = set(ids)
    while waiting:
        frame = socket.receive_json()
        if frame["type"] in kinds:
            waiting.discard(frame["id"])


@pytest.mark.skipif(not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="opt-in measurement")
def test_live_on_five_years_of_history(admin_client: TestClient, db_session: Session) -> None:
    accounts = _seed(db_session)
    paths = [
        "/accounts",
        "/networth",
        "/networth/series",
        "/forecast",
        "/attention/summary",
        "/transactions",
        "/budgets",
        "/schedules",
        "/spending/summary",
        "/agent-requests/summary",
        "/config/agent-ui",
        "/clock",
        *(f"/accounts/{account}/balance/series" for account in accounts),
    ]
    writer = _token(admin_client, "Example Writer", ["read", "write"])
    with TestClient(create_app()) as client:
        hub: live_hub.Hub = client.app.state.live_hub  # type: ignore[attr-defined]
        with (
            client.websocket_connect("/live", headers=_browser(admin_client)) as first,
            client.websocket_connect("/live", headers=_browser(admin_client)) as second,
        ):
            for socket in (first, second):
                assert socket.receive_json()["type"] == "ready"
            began = time.perf_counter()
            for index, path in enumerate(paths):
                first.send_json({"type": "subscribe", "id": f"s{index}", "path": path})
            _drain(first, {f"s{index}" for index in range(len(paths))}, ("snapshot",))
            snapshots = time.perf_counter() - began
            for index, path in enumerate(paths):
                second.send_json({"type": "subscribe", "id": f"s{index}", "path": path})
            _drain(second, {f"s{index}" for index in range(len(paths))}, ("snapshot",))
            time.sleep(1)

            before = hub.runs
            began = time.perf_counter()
            created = client.post(
                "/transactions",
                headers=_bearer(writer),
                json={
                    "account": "assets.bench_0",
                    "category": "expenses.bench_bills",
                    "amount": "-12.34",
                    "date": today().isoformat(),
                    "status": "posted",
                },
            )
            assert created.status_code == 201, created.text
            _drain(first, {"s5"}, ("update",))
            one_write = time.perf_counter() - began
            time.sleep(1.5)
            one_write_runs = hub.runs - before

            before = hub.runs
            began = time.perf_counter()
            for n in range(10):
                assert client.post(
                    "/transactions",
                    headers=_bearer(writer),
                    json={
                        "account": f"assets.bench_{n}",
                        "category": "expenses.bench_bills",
                        "amount": "-1.00",
                        "date": today().isoformat(),
                        "status": "posted",
                    },
                ).is_success
            burst_posts = time.perf_counter() - began
            time.sleep(3)
            burst_runs = hub.runs - before

    ledger_keys = sum(1 for path in paths if path not in ("/config/agent-ui", "/clock"))
    print(
        f"\n/live at scale: {len(paths)} subscriptions per tab, two tabs;"
        f" first snapshots {snapshots * 1000:.0f} ms;"
        f" one write to its updates {one_write * 1000:.0f} ms with {one_write_runs} re-runs;"
        f" ten writes in {burst_posts * 1000:.0f} ms caused {burst_runs} re-runs"
    )
    # One re-run per (path, query, principal): two tabs do not double it.
    assert one_write_runs <= ledger_keys
    assert burst_runs <= ledger_keys * 10
