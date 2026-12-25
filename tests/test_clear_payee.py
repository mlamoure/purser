"""PATCH /transactions/{id} with a null payee takes the payee off (#1592)."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from purser.models import Payee
from tests.conftest import today
from tests.test_hand_entry_settlement import CHECKING, DINING, SAVINGS, UTILITIES, _session
from tests.test_hand_entry_settlement import seeded as seeded

pytestmark = pytest.mark.usefixtures("seeded")


def _ok(resp: Any) -> Any:
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _entry(client: TestClient, status: str) -> str:
    body = {
        "account": CHECKING,
        "category": UTILITIES,
        "amount": "-42.00",
        "date": today().isoformat(),
        "payee": "Added By Mistake",
        "status": status,
    }
    return str(_ok(client.post("/transactions", json=body))["id"])


@pytest.mark.parametrize("status", ["pending", "posted"])
@pytest.mark.parametrize("cleared", [None, ""])
def test_a_null_or_empty_payee_clears_it(
    client: TestClient, status: str, cleared: str | None
) -> None:
    row = _entry(client, status)
    assert _ok(client.patch(f"/transactions/{row}", json={"payee": cleared}))["payee"] is None
    detail = _ok(client.get(f"/transactions/{row}"))
    assert detail["payee"] is None
    assert (detail["category_path"], detail["status"]) == (UTILITIES, status)
    with _session() as session:  # no payee with an empty name was made
        assert session.scalar(select(func.count()).select_from(Payee)) == 1


@pytest.mark.parametrize("status", ["pending", "posted"])
def test_an_absent_payee_is_left_alone(client: TestClient, status: str) -> None:
    row = _entry(client, status)
    _ok(client.patch(f"/transactions/{row}", json={"category": DINING, "memo": None}))
    detail = _ok(client.get(f"/transactions/{row}"))
    assert (detail["payee"], detail["category_path"]) == ("Added By Mistake", DINING)


def test_a_posted_transfer_loses_its_payee(client: TestClient) -> None:
    body = {
        "from_account": CHECKING,
        "to_account": SAVINGS,
        "amount": "42.00",
        "date": today().isoformat(),
        "payee": "Added By Mistake",
        "status": "posted",
    }
    row = _ok(client.post("/transactions/transfer", json=body))["id"]
    _ok(client.patch(f"/transactions/{row}", json={"payee": None}))
    assert _ok(client.get(f"/transactions/{row}"))["payee"] is None
