"""How long a full batch of position events takes (#909, decision 368).
Opt-in, like the other release measurements:

RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_position_events_batch_benchmark.py -s

A batch of 500 events (purchases with cash and lots, then sales naming
their lots first in, first out) on one position, previewed and then
committed. Prints the seconds each takes. Synthetic data only."""

import os
import time
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import Engine

from purser import db, ledger
from purser.holdings import batch as event_batch
from purser.holdings import service
from tests.conftest import today

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="opt-in measurement"
)


def test_a_500_event_batch(migrated_engine: Engine) -> None:
    with db.get_sessionmaker()() as session:
        account = ledger.create_account(
            session,
            name="Plan",
            type_="brokerage",
            path=f"assets.bench_{uuid.uuid4().hex[:10]}",
            actor_token_id=None,
        )
        ledger.update_account(
            session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
        symbol = f"BN{uuid.uuid4().hex[:6].upper()}"
        start = today() - timedelta(days=600)
        items = []
        for i in range(400):
            items.append(
                event_batch.BatchItem(
                    kind="buy",
                    occurred_on=start + timedelta(days=i),
                    quantity=Decimal("2"),
                    price=Decimal("10.25"),
                    funded_from="cash",
                    lot=service.LotSpec(acquisition="buy"),
                )
            )
        for i in range(100):
            items.append(
                event_batch.BatchItem(
                    kind="sell",
                    occurred_on=start + timedelta(days=400 + i),
                    quantity=Decimal("3"),
                    price=Decimal("11.50"),
                    proceeds_to="cash",
                    lot_method="fifo",
                )
            )
        request = event_batch.BatchIn(account=str(account.id), symbol=symbol, items=tuple(items))
        began = time.perf_counter()
        dry = event_batch.record(session, request, token=None)
        previewed = time.perf_counter() - began
        assert dry.refusal is None, dry.refusal
        began = time.perf_counter()
        done = event_batch.record(
            session, request, dry_run=False, expect_hash=dry.plan_hash, token=None
        )
        committed = time.perf_counter() - began
        assert done.applied
        print(f"\n500-event batch: dry run {previewed:.1f} s, commit {committed:.1f} s")
        session.rollback()
