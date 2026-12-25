"""Opt-in measurement: a register's reads on a 50,000-row account (#1491, #1432-#1434).

RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_register_read_scale.py -s

What a register reads when it opens, timed through the HTTP app (the audit
middleware and the disclosure layer are part of every number), on the
synthetic ledger of ``tests/register_scale_seed.py``: a bank-fed account with
50,000 register rows and one with 6,000 among twenty others, five years of
history and four years of fetches, every eighth row of the last year split
(a third of them with an ``[Account]`` line on another fed account, whose
register is read too). Median of three after one warm-up read
(a read over five seconds is measured once), requests one after another.
A browser's or a native client's session writes its audit row after the
body is sent; this client is a session too, so the audit row's cost is
outside these numbers as it is outside what a person waits for. Timings
are evidence, not a wall-clock pass/fail threshold.
"""

import os
import statistics
import time

import pytest
from fastapi.testclient import TestClient

from purser import db
from tests.register_scale_seed import add_splits, seed

SAMPLES = 3
SLOW_MS = 5_000
DEFAULT_VIEW = "status=pending&status=posted&status=unmatched"


def _median_ms(client: TestClient, url: str) -> tuple[float, int]:
    began = time.perf_counter()
    response = client.get(url)  # warm-up (and the first read's lazy work)
    assert response.status_code == 200, response.text
    if (warm := (time.perf_counter() - began) * 1000) > SLOW_MS:
        # A read this slow is measured once: the warm-up is the number.
        return warm, len(response.content)
    timings = []
    for _ in range(SAMPLES):
        began = time.perf_counter()
        response = client.get(url)
        timings.append((time.perf_counter() - began) * 1000)
        assert response.status_code == 200, response.text
    return statistics.median(timings), len(response.content)


def reads(account: str) -> dict[str, str]:
    """Every request the web register makes when an account opens (#1491 item 12)."""
    page = f"/transactions?account={account}&with_category_provenance=true"
    return {
        "default view, 50 rows": f"{page}&{DEFAULT_VIEW}&limit=50",
        "default view, 50 rows, no count": f"{page}&{DEFAULT_VIEW}&limit=50&include_total=false",
        "default view, 200 rows, no count": (
            f"{page}&{DEFAULT_VIEW}&limit=200&include_total=false"
        ),
        "default view, 200 rows": f"{page}&{DEFAULT_VIEW}&limit=200",
        "default view, 200, no provenance": (
            f"/transactions?account={account}&{DEFAULT_VIEW}&limit=200"
        ),
        "pending+posted, 50 rows": f"{page}&limit=50",
        "pending+posted, 200 rows": f"{page}&limit=200",
        "Not cleared, 50 rows": f"{page}&status=unmatched&limit=50",
        "Upcoming, 50 rows": f"{page}&status=upcoming&limit=50",
        "review count": (
            f"/transactions?account={account}&status=pending&status=posted"
            "&needs_review=true&limit=1"
        ),
        **{
            f"sorted by {sort}, 50 rows": f"/transactions?account={account}&limit=50&sort={sort}"
            for sort in ("amount", "category", "cleared", "payee")
        },
        "account detail": f"/accounts/{account}",
        "accounts": "/accounts",
        "proposed matches": "/matching/proposed",
        "merges": f"/merges?account={account}",
        "transfer candidates (account)": f"/matching/transfer-candidates?account={account}",
        "transfer candidates (all)": "/matching/transfer-candidates",
    }


@pytest.mark.timeout(3600)
@pytest.mark.skipif(not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="opt-in measurement")
def test_register_reads_on_a_fifty_thousand_row_account(admin_client: TestClient) -> None:
    # BENCH_READS="review|detail" times only the reads whose names hold one.
    only = os.environ.get("BENCH_READS", "")
    began = time.perf_counter()
    with db.get_sessionmaker()() as session:
        seeded = seed(session)
        lines_to = seeded.others[0]
        accounts = {
            "6,000-row": str(seeded.mid.id),
            "50,000-row": str(seeded.big.id),
            # The account the splits' [Account] lines book to: its register
            # lists other accounts' splits (each read for its entries).
            "split lines' account": str(lines_to.id),
        }
    made = sum(
        add_splits(admin_client, account, account_line=lines_to.path)
        for account in (seeded.mid, seeded.big)
    )
    print(
        f"\nseeded {seeded.rows} transaction rows and {made} splits in "
        f"{time.perf_counter() - began:.0f} s"
    )
    for label, account in accounts.items():
        total = admin_client.get(f"/transactions?account={account}&limit=1").json()["total"]
        print(f"\n{label} account: {total} register rows (pending+posted)")
        for name, url in reads(account).items():
            if only and not any(word in name for word in only.split("|")):
                continue
            ms, size = _median_ms(admin_client, url)
            print(f"{name:34} {ms:8.0f} ms {size / 1024:8.1f} KiB")
