# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Opt-in measurement: tags on schedules and rules on a large ledger (#1728).

RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_tags_rules_scale.py -s

Schedules and history: the synthetic ledger of ``tests/register_scale_seed.py``
with 60 schedules. Times the reads that carry an occurrence (the schedules,
one schedule, the upcoming rows, the forecast) and a schedule's edit, which a
build without tags can run too; then again with three tags on each schedule,
and a tag rule's preview and apply on about six thousand transactions.

Import: one sync of 3,000 rows with 50 rename rules (a build without tags runs
it too), and with 50 more rules that only tag.
Timings are evidence, not a pass/fail threshold.
"""

import os
import time
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from purser import db
from tests.conftest import today
from tests.register_scale_seed import seed
from tests.test_feed import (  # noqa: F401 (fixture re-export)
    FeedHarness,
    _recent_epoch,
    feed_env,
    harness,
    payload_of,
)
from tests.test_memos import _ok
from tests.test_tags_scale import _read, _timed

SCHEDULES = 60
RULES = 50
IMPORTED = 3_000
AUTOVACUUM = "off"

pytestmark = [
    pytest.mark.timeout(3600),
    pytest.mark.skipif(not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="opt-in measurement"),
]


def _has_tags(client: TestClient) -> bool:
    """Whether this build's schedules and rules take tags."""
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    return "tags" in schemas["RuleCreate"]["properties"]


def _rename(client: TestClient, n: int, **action: Any) -> str:
    body = {
        "type": "rename",
        "match_field": "payee_or_description",
        "match_mode": "contains",
        "match_text": f"example merchant {n:03d}",
        "activate": True,
        **action,
    }
    return str(_ok(client.post("/rules", json=body))["id"])


def test_schedules_and_history(admin_client: TestClient) -> None:
    client = admin_client
    with db.get_sessionmaker()() as session:
        seeded = seed(session)
        owner, mid = seeded.others[0], seeded.mid
        account, mid_id = owner.path, str(mid.id)
        owner_id = str(owner.id)
    began = time.perf_counter()
    made = [
        _ok(
            client.post(
                "/schedules",
                json={
                    "account": account,
                    "category": "expenses.uncategorized",
                    "rrule": "FREQ=WEEKLY",
                    "dtstart": (today() + timedelta(days=1 + n % 7)).isoformat(),
                    "amount": f"-{n + 10}.00",
                    "payee": f"Example Biller {n:02d}",
                },
            )
        )["id"]
        for n in range(SCHEDULES)
    ]
    each = (time.perf_counter() - began) * 1000 / SCHEDULES
    print(f"\n{seeded.rows} transaction rows, {SCHEDULES} schedules, {each:.0f} ms to make one")
    reads = {
        "the schedules": "/schedules",
        "one schedule": f"/schedules/{made[0]}",
        "upcoming rows, 200": "/transactions?limit=200&status=expected",
        "register with upcoming, 50": f"/transactions?account={owner_id}&limit=50",
        "forecast, 90 days": f"/forecast?account={account}&days=90",
    }

    def timed(what: str) -> None:
        print(what)
        for name, url in reads.items():
            _read(client, name, url)
        took = [
            _timed(lambda n=n: client.patch(f"/schedules/{made[1]}", json={"amount": f"-{n}.00"}))[
                0
            ]
            for n in range(70, 80)
        ]
        print(f"{'an edit of one schedule':44} {sorted(took)[5]:8.0f} ms")

    def over_history(rule: str, *dry_runs: bool) -> None:
        for dry_run in dry_runs:
            ms, body = _timed(
                lambda dry=dry_run: client.post(
                    f"/rules/{rule}/apply-history", json={"dry_run": dry}
                )
            )
            what = f"history, {'preview' if dry_run else 'apply'}"
            print(f"{what:44} {ms:8.0f} ms  {body['matched']} matched {body.get('tagged')} tagged")

    old_rows = {"match_text": "synthetic pos purchase", "account_ids": [mid_id]}
    timed("no tags")
    print("a rename rule without tags")
    over_history(_rename(client, 0, payee_name="Example Shop", **old_rows), True, True, False)
    if not _has_tags(client):
        return
    names = [f"Synthetic tag {n}" for n in range(9)]
    for name in names:
        _ok(client.post("/tags", json={"name": name}))
    took = [
        _timed(
            lambda n=n, sid=sid: client.patch(
                f"/schedules/{sid}", json={"tags": [names[(n + i) % 9] for i in range(3)]}
            )
        )[0]
        for n, sid in enumerate(made)
    ]
    timed("three tags on each schedule")
    print(f"{'tagging one schedule':44} {sorted(took)[SCHEDULES // 2]:8.0f} ms")

    print("a rule that only tags")
    over_history(_rename(client, 1, tags=names[:1], **old_rows), True, True, False, True)
    print(f"{'deleting that tag':44} ", end="")
    tag = next(t for t in _ok(client.get("/tags")) if t["name"] == names[0])
    print(f"{_timed(lambda: client.delete(f'/tags/{tag["id"]}'))[0]:8.0f} ms")


def _import(harness: FeedHarness, tag_rules: int) -> None:
    client = harness.client
    # An automatic ANALYZE in the middle of this one long transaction sees the
    # tables as empty, and the plans it leaves take minutes: a matter of when
    # its minute comes round, not of what is measured.
    with db.get_engine().connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text(f"ALTER SYSTEM SET autovacuum = {AUTOVACUUM}"))
        conn.execute(text("SELECT pg_reload_conf()"))
    for n in range(RULES):
        _rename(client, n, payee_name=f"Example Shop {n:03d}")
    if tag_rules:
        for n in range(10):
            _ok(client.post("/tags", json={"name": f"Synthetic tag {n}"}))
        for n in range(tag_rules):
            _rename(client, n, tags=[f"Synthetic tag {n % 10}", f"Synthetic tag {(n + 1) % 10}"])
    harness.use_payload(payload_of([]))
    connection = harness.connect()
    harness.map_new(connection, "Demo Checking", "assets.checking")
    rows = [
        {
            "id": f"row-{n}",
            "posted": _recent_epoch(1 + n % 30),
            "amount": f"-{n % 900 + 1}.{n % 100:02d}",
            "description": f"EXAMPLE MERCHANT {n % 80:03d} STORE {n}",
        }
        for n in range(IMPORTED)
    ]
    harness.use_payload(payload_of(rows))
    began, worked = time.perf_counter(), time.process_time()
    harness.sync(connection)
    took, worked = time.perf_counter() - began, time.process_time() - worked
    found = _ok(client.get("/transactions", params={"limit": 1}))["total"]
    name = f"a sync, {RULES} rename and {tag_rules} tag rules"
    print(f"\n{name:44} {took:8.1f} s, {worked:.1f} s of it in Python  {found} rows")


def test_an_import(harness: FeedHarness) -> None:
    _import(harness, 0)


def test_an_import_with_tag_rules(harness: FeedHarness) -> None:
    if not _has_tags(harness.client):
        pytest.skip("this build has no tags on rules")
    _import(harness, RULES)
