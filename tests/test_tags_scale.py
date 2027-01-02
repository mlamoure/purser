"""Opt-in measurement: what tags cost on a large ledger (#1728).

RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_tags_scale.py -s

The synthetic ledger of ``tests/register_scale_seed.py`` (one account with
50,000 register rows, one with 6,000, twenty more), with 40 tags, 5,000
tagged transactions and 500 tagged split lines. Times the Transactions list
and a register with no tag filter, which a build without tags can run too
(the tagged part is left out there), then with the filter, with ``tag:`` in
the search text, the list of tags, and the calls that write many. Then the
reads of the Spending page for this year and for all time: as they are without
a tag, limited to one, and grouped by tag. Median of 25 after one warm-up.
Then what one call of the two agent tools adds to a session.
Timings are evidence, not a pass/fail threshold.
"""

import os
import statistics
import time
import uuid
from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from purser import db
from purser.lineage import chain_head_clause
from purser.models import Transaction
from tests import test_mcp
from tests.conftest import today as ledger_day
from tests.register_scale_seed import add_splits, seed
from tests.test_memos import _ok

SAMPLES = 25
TAGS = 40
ROWS = 5_000
LINES = 500


def _timed(call: Any) -> tuple[float, Any]:
    began = time.perf_counter()
    response = call()
    assert response.status_code in (200, 201), response.text
    return (time.perf_counter() - began) * 1000, response.json()


def _mcp_time(url: str, token: str, calls: list[Any]) -> float:
    began = time.perf_counter()
    assert not any("error" in answer for answer in test_mcp._mcp_call(url, token, calls))
    return (time.perf_counter() - began) * 1000


def _spending(tag: str | None = None) -> dict[str, str]:
    """The Spending page's reads, for this year so far and for all time, each
    with its change from as long a period before."""
    today = ledger_day()
    first = date(today.year, 1, 1) - timedelta(days=365)  # a whole year, on any day of one
    spans = {
        "a year": (first, today, first - timedelta(days=365), today - timedelta(days=365)),
        "all time": (date(2000, 1, 1), today, date(1980, 1, 1), date(1999, 12, 31)),
    }
    reads = {}
    for name, (start, end, before, until) in spans.items():
        window = f"start={start}&end={end}"
        earlier = f"previous_start={before}&previous_end={until}"
        only = f"&tag={tag}" if tag else ""
        summary = f"/spending/summary?{window}{only}"
        reads |= {
            f"{name}: tiles and categories": f"/charts/spending?{window}&{earlier}&limit=200{only}",
            f"{name}: payees": f"{summary}&group_by=payee&limit=50&{earlier}",
            f"{name}: months": f"{summary}&group_by=month&limit=200",
        }
        if tag is not None:
            reads[f"{name}: a tag's categories"] = f"{summary}&group_by=category&rollup=true"
    return reads


def _by_tag() -> dict[str, str]:
    return {
        name.replace("payees", "compare tags"): url.replace("=payee", "=tag").replace("50", "200")
        for name, url in _spending().items()
        if "payees" in name
    }


def _read(client: TestClient, name: str, url: str) -> None:
    _timed(lambda: client.get(url))
    taken = [_timed(lambda: client.get(url)) for _ in range(SAMPLES)]
    body = taken[0][1]
    found = len(body)
    if isinstance(body, dict):
        found = body.get("group_count", body.get("total"))
    print(f"{name:44} {statistics.median(ms for ms, _ in taken):8.0f} ms  {found} found")


@pytest.mark.timeout(3600)
@pytest.mark.skipif(not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="opt-in measurement")
def test_tags_on_a_large_ledger(admin_client: TestClient) -> None:
    client = admin_client
    with db.get_sessionmaker()() as session:
        seeded = seed(session)
        big, mid, lines_to = str(seeded.big.id), str(seeded.mid.id), seeded.others[0].path
    splits = add_splits(client, seeded.mid, every=2, account_line=lines_to)
    print(f"\n{seeded.rows} transaction rows, {splits} splits")
    has_tags = client.get("/tags").status_code == 200
    untagged = {
        "Transactions, 50 rows": "/transactions?limit=50",
        "Transactions, 200 rows": "/transactions?limit=200",
        "register, 50 rows": f"/transactions?account={big}&limit=50",
        "register, 200 rows": f"/transactions?account={big}&limit=200",
        "register with splits, 200 rows": f"/transactions?account={mid}&limit=200",
        "Transactions, a word in the search": "/transactions?limit=50&q=merchant",
        **_spending(),
    }
    for name, url in untagged.items():
        _read(client, name, url)
    if not has_tags:
        return

    made = [
        _timed(lambda n=n: client.post("/tags", json={"name": f"Synthetic tag {n:02d}"}))[1]["id"]
        for n in range(TAGS)
    ]
    ids = [uuid.UUID(tag) for tag in made]
    with db.get_sessionmaker().begin() as session:
        heads = session.scalars(
            select(Transaction.stable_id)
            .where(
                Transaction.status == "posted",
                Transaction.superseded_by.is_(None),
                Transaction.is_reversal.is_(False),
                chain_head_clause(),
            )
            .order_by(Transaction.id)
        ).all()
        stable = heads[:: len(heads) // ROWS][:ROWS]
        session.execute(
            text("INSERT INTO transaction_tags (stable_id, tag_id) VALUES (:row, :tag)"),
            [{"row": row, "tag": ids[i % TAGS]} for i, row in enumerate(stable)],
        )
        lines = list(
            session.scalars(
                text(
                    "SELECT p.id FROM postings p JOIN transactions t ON t.id = p.transaction_id"
                    " WHERE t.split_account_id IS NOT NULL AND t.superseded_by IS NULL"
                    " AND NOT t.is_reversal AND p.account_id <> t.split_account_id"
                    " ORDER BY p.id LIMIT :lines"
                ),
                {"lines": LINES},
            )
        )
        session.execute(
            text("INSERT INTO posting_tags (posting_id, tag_id) VALUES (:line, :tag)"),
            [{"line": line, "tag": ids[i % TAGS]} for i, line in enumerate(lines)],
        )
    print(f"\n{TAGS} tags on {len(stable)} transactions and {len(lines)} split lines")
    for name, url in untagged.items():
        _read(client, name, url)
    one = made[3]
    for name, url in {
        "Transactions, tag filter": f"/transactions?limit=50&tag={one}",
        "register, tag filter": f"/transactions?account={big}&limit=50&tag={one}",
        "Transactions, tag: in the search": '/transactions?limit=50&q=tag:"Synthetic tag 03"',
        "Transactions, tag: matching all 40": "/transactions?limit=50&q=tag:synthetic",
        "Transactions, -tag: in the search": '/transactions?limit=50&q=-tag:"Synthetic tag 03"',
        "the list of tags": "/tags",
        "Transactions, a category of the tag": f"/transactions?tag={one}&category=expenses",
        "Transactions, no tag": "/transactions?untagged=true&category=expenses",
        **{f"one tag, {name}": url for name, url in _spending(one).items()},
        **_by_tag(),
    }.items():
        _read(client, name, url)

    print()
    token = _ok(client.post("/tokens", json={"name": "scale", "scopes": ["read"]}))["token"]
    server = test_mcp.LiveServer()
    server.start()
    for name, call in {
        "spending_summary": ("spending_summary", {}),
        "spending_summary, one tag": ("spending_summary", {"tag": "synthetic tag 03"}),
        "spending_summary, one tag against last year": (
            "spending_summary",
            {"tag": "synthetic tag 03", "period": "this-year", "baseline": "last_year"},
        ),
        "spending_summary, compare tags": ("spending_summary", {"group_by": "tag"}),
        "search_transactions": ("search_transactions", {}),
        "search_transactions, one tag": ("search_transactions", {"tag": "synthetic tag 03"}),
    }.items():
        # One session of one call, then of four: what one more call costs.
        once, four = (_mcp_time(server.url, token, [call] * n) for n in (1, 4))
        print(f"{name:44} {(four - once) / 3:8.0f} ms")
    server.stop()

    print()
    page = [str(row) for row in stable[:200]]
    many = "/transactions/selection/tags"
    for name, call in {
        "state of 200 rows": lambda: client.post(f"{many}/state", json={"transaction_ids": page}),
        "state of every row": lambda: client.post(f"{many}/state", json={}),
        "add to 200 rows": lambda: client.post(
            many, json={"transaction_ids": page, "add": [made[0]]}
        ),
        "add to the 6,000-row account": lambda: client.post(
            many, params={"account": mid}, json={"add": [made[1]]}
        ),
        "merge that tag into another": lambda: client.post(
            f"/tags/{made[1]}/merge", json={"into": made[2]}
        ),
        "delete that one": lambda: client.delete(f"/tags/{made[2]}"),
    }.items():
        ms, body = _timed(call)
        said = {k: v for k, v in body.items() if k != "tags"}
        print(f"{name:44} {ms:8.0f} ms  {said}")
    assert client.get("/transactions", params={"tag": str(uuid.uuid4())}).status_code == 422
