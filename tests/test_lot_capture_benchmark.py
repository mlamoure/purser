"""How long the largest lot capture takes (decision 367). Opt-in:

RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_lot_capture_benchmark.py -s

A lot CSV at the bounds ``captures.MAX_SYMBOLS`` and ``captures.MAX_ROWS``
set: 200 symbols of 50 lots, and 20 symbols of 500 lots (half of them closed
lots), each previewed then committed on an account whose holdings come from
the feed. Prints the seconds each takes. Synthetic data only."""

import os
import time
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import Engine

from purser import db
from purser.holdings import captures, lot_import
from tests.conftest import today
from tests.test_lots_feed import _account, _feed

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="opt-in measurement"
)


def _file(symbols: int, per: int, closed: bool) -> tuple[str, dict[str, str]]:
    lines = ["Symbol,Date Acquired,Date Sold,Quantity,Total Cost,Proceeds"]
    counts: dict[str, str] = {}
    for s in range(symbols):
        symbol = f"B{s:03d}{uuid.uuid4().hex[:4].upper()}"
        held = 0
        for n in range(per):
            acquired = (today() - timedelta(days=3000 - n * 5)).isoformat()
            if closed and n % 2:
                sold = (today() - timedelta(days=40 + n % 30)).isoformat()
                lines.append(f"{symbol},{acquired},{sold},1,8.00,12.00")
            else:
                lines.append(f"{symbol},{acquired},,2,16.00,")
                held += 2
        counts[symbol] = str(held)
    return "\n".join(lines) + "\n", counts


@pytest.mark.parametrize(("symbols", "per", "closed"), [(200, 50, False), (20, 500, True)])
def test_the_largest_capture(migrated_engine: Engine, symbols: int, per: int, closed: bool) -> None:
    assert symbols <= captures.MAX_SYMBOLS and symbols * per <= captures.MAX_ROWS
    content, counts = _file(symbols, per, closed)
    with db.get_sessionmaker()() as session:
        account = _account(session)
        _feed(session, account, today() - timedelta(days=30), counts)
        data = lot_import.ImportIn(account=str(account.id), content=content)
        began = time.perf_counter()
        planned = lot_import.preview(session, data)
        previewed = time.perf_counter() - began
        assert not planned.conflicts, [c for s in planned.symbols for c in s.plan.conflicts][:3]
        began = time.perf_counter()
        lot_import.commit(session, data, expect_hash=planned.plan_hash, token=None)
        committed = time.perf_counter() - began
        print(
            f"\n{symbols} symbols x {per} rows: preview {previewed:.1f} s, commit {committed:.1f} s"
        )
        session.rollback()
