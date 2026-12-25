"""Opt-in measurement: completing a payee on a 50,000-row account (#1591).

RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_payees_scale.py -s

Timed through the HTTP app (the audit middleware and the disclosure layer are
part of every number) on the synthetic ledger of
``tests/register_scale_seed.py``, with 5,000 payees: what years of raw bank
text leaves. Every keystroke of a name is a request, so the widest answers
(nothing typed, one letter) matter as much as the narrow ones. Medians and the
slowest of the samples, requests one after another. Timings are evidence, not
a wall-clock pass/fail threshold.
"""

import os
import statistics
import time

import pytest
from fastapi.testclient import TestClient

from purser import db
from purser.search import textcache
from tests.register_scale_seed import seed

SAMPLES = 9


@pytest.mark.timeout(1800)
@pytest.mark.skipif(not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="opt-in measurement")
def test_completing_a_payee_on_a_fifty_thousand_row_account(admin_client: TestClient) -> None:
    textcache.reset()
    with db.get_sessionmaker()() as session:
        # One fetch a day and few other accounts: neither is what this reads,
        # and seeding is most of the run.
        seeded = seed(session, others=5, fetches_per_day=1, payee_names=5_000)
        account = str(seeded.big.id)
    print(f"\n{seeded.rows} transaction rows, 5,000 payees")
    try:
        for source in ("decrypting", "text cache"):
            if source == "text cache":
                print(f"cache built in {textcache.warm().built_seconds:.1f} s")
            for typed in ("", "s", "merchant", "merchant 12", "merchant 1234"):
                for scope in ({}, {"account": account}):
                    timings = []
                    for _ in range(SAMPLES + 1):
                        began = time.perf_counter()
                        answer = admin_client.get("/payees", params={"q": typed, **scope})
                        timings.append((time.perf_counter() - began) * 1000)
                        assert answer.status_code == 200, answer.text
                    timings = timings[1:]  # the first is the warm-up
                    print(
                        f"{source:11} q={typed!r:16} {'account' if scope else 'ledger':8}"
                        f"{statistics.median(timings):7.0f} ms (max {max(timings):.0f}) "
                        f"{len(answer.json()['items'])} payees, {len(answer.content)} bytes"
                    )
    finally:
        textcache.reset()
