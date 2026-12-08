"""Reassembling two posted fragments preserves the register's exact movement."""

import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine

from tests.conftest import today
from tests.test_historical_edits import apply, preview, undo
from tests.test_matching import _imported
from tests.test_splits import CHECKING, SALARY, TAXES, _balances, _head, _ok, _postings, seeded  # noqa: F401

positive_money = st.decimals(min_value="0.0001", max_value="9999.9999", places=4)


@pytest.mark.usefixtures("seeded")
@settings(
    max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@example(wages=Decimal("1.0001"), deduction=Decimal("1.0001"))
@given(wages=positive_money, deduction=positive_money)
def test_reassembly_balances_retry_and_exact_undo(
    client: TestClient, migrated_engine: Engine, wages: Decimal, deduction: Decimal
) -> None:
    case = uuid.uuid4().hex
    anchor, fragment = [
        _imported(
            client,
            migrated_engine,
            CHECKING,
            str(amount),
            today(),
            payee=f"Example {case} {i}",
            content_hash=f"{case}-{i}",
        )
        for i, amount in enumerate((wages, -deduction))
    ]
    originals = [_postings(migrated_engine, tx_id) for tx_id in (anchor, fragment)]
    balances = _balances(client)
    net = wages - deduction
    body = {
        "source_ids": [fragment],
        "amount": str(net),
        "lines": [
            {"category": SALARY, "amount": str(wages)},
            {"category": TAXES, "amount": str(-deduction)},
        ],
    }
    reviewed = preview(client, anchor, body)
    retry = str(uuid.uuid4())
    receipt = _ok(apply(client, anchor, body, reviewed, retry_key=retry))
    assert _ok(apply(client, anchor, body, reviewed, retry_key=retry)) == receipt
    assert dict(_postings(migrated_engine, receipt["transaction_id"])) == {
        CHECKING: net,
        SALARY: -wages,
        TAXES: deduction,
    }
    assert _balances(client) == balances
    undo(client, receipt)
    assert _balances(client) == balances
    for tx_id, original in zip((anchor, fragment), originals, strict=True):
        assert _postings(migrated_engine, tx_id) == original
        assert _postings(migrated_engine, _head(tx_id)) == original
