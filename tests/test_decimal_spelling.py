"""No decimal Purser writes out is in exponent notation (#1211 follow-up).

A NUMERIC(24,10) zero comes back from Postgres as ``Decimal('0E-10')`` and a
ten-place tick as ``Decimal('1E-10')``; ``str`` prints both in exponent
notation. Every REST field, event and audit payload, and MCP answer spells a
quantity or price in plain digits: a stored figure at its column's ten
places (``"0.0000000000"``), a NUMERIC(20,4) amount exactly as before.
Synthetic data only.
"""

import json
import re
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import db
from purser.decimals import json_default, plain
from purser.models import AuditLog, Event
from tests.conftest import today
from tests.test_mcp import LiveServer, _mcp_call, live_server  # noqa: F401

# A JSON string value that is a number in exponent notation ("0E-10").
EXPONENT = re.compile(r'"-?\d+(\.\d+)?[eE][+-]?\d+"')


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (Decimal("0E-10"), "0.0000000000"),
        (Decimal("-0E-10"), "0.0000000000"),
        (Decimal("1E-10"), "0.0000000001"),
        (Decimal("0.0000001"), "0.0000001"),
        (Decimal("1.000E-7"), "0.0000001000"),
        (Decimal("12.3400"), "12.3400"),  # money: as str gave it
        (Decimal("-0.0001"), "-0.0001"),
        (Decimal("1E+3"), "1000"),
    ],
)
def test_plain_never_writes_an_exponent(value: Decimal, text: str) -> None:
    assert plain(value) == text
    assert json.dumps({"q": value}, default=json_default) == json.dumps({"q": text})


def _no_exponent(text: str) -> None:
    assert not EXPONENT.search(text), text


@pytest.fixture
def broker(admin_client: TestClient) -> str:
    resp = admin_client.post(
        "/accounts", json={"name": "Broker", "type": "brokerage", "path": "assets.plan"}
    )
    account_id: str = resp.json()["id"]
    resp = admin_client.patch(f"/accounts/{account_id}", json={"holdings_source": "manual"})
    assert resp.status_code == 200, resp.text
    return account_id


def _symbol() -> str:
    return f"Z{uuid.uuid4().hex[:6].upper()}"


def test_zero_and_tiny_quantities_and_prices_read_in_plain_digits(
    broker: str,
    admin_client: TestClient,
    live_server: LiveServer,  # noqa: F811
) -> None:
    sold, tiny = _symbol(), _symbol()
    day = (today() - timedelta(days=5)).isoformat()
    # A position bought and sold out: its quantity is a NUMERIC(24,10) zero.
    resp = admin_client.post(
        f"/accounts/{broker}/positions", json={"symbol": sold, "quantity": "1", "as_of": day}
    )
    assert resp.status_code == 201, resp.text
    sold_id = resp.json()["id"]
    resp = admin_client.post(
        f"/positions/{sold_id}/events",
        json={
            "kind": "sell",
            "quantity": "1",
            "price": "2",
            "occurred_on": (today() - timedelta(days=2)).isoformat(),
            "proceeds_to": "none",
        },
    )
    assert resp.status_code == 201, resp.text
    # A ten-place tick at a close below a millionth.
    resp = admin_client.post(
        f"/accounts/{broker}/positions",
        json={"symbol": tiny, "quantity": "0.0000000001", "as_of": day},
    )
    assert resp.status_code == 201, resp.text
    resp = admin_client.post("/prices", json={"symbol": tiny, "date": day, "close": "0.0000001"})
    assert resp.status_code == 200, resp.text
    _no_exponent(resp.text)

    positions = admin_client.get(f"/accounts/{broker}/positions?include_closed=true")
    _no_exponent(positions.text)
    by_symbol = {p["symbol"]: p for p in positions.json()}
    assert by_symbol[sold]["quantity"] == "0.0000000000"
    assert by_symbol[tiny]["quantity"] == "0.0000000001"
    assert by_symbol[tiny]["price"] == "0.0000001000"
    assert by_symbol[tiny]["market_value"] == "0.0000"  # money as before

    events = admin_client.get(f"/positions/{sold_id}/events")
    _no_exponent(events.text)
    summary = admin_client.get(f"/accounts/{broker}/holdings/summary")
    _no_exponent(summary.text)
    (line,) = [x for x in summary.json()["lines"] if x["symbol"] == tiny]
    assert (line["quantity"], line["price"]) == ("0.0000000001", "0.0000001000")
    portfolio = admin_client.get("/holdings/portfolio")
    _no_exponent(portfolio.text)
    status = admin_client.get("/prices/status")
    _no_exponent(status.text)
    _no_exponent(admin_client.get(f"/prices?symbol={tiny}").text)

    # Event and audit payloads.
    with db.get_sessionmaker()() as session:
        payloads = [
            e.payload for e in session.execute(select(Event)).scalars() if e.payload is not None
        ]
        audits = [
            a.before_after
            for a in session.execute(select(AuditLog)).scalars()
            if a.action.startswith(("position.", "price."))
        ]
    _no_exponent(json.dumps(payloads))
    _no_exponent(json.dumps(audits))
    assert any(p.get("quantity_held") == "0.0000000000" for p in payloads)

    # MCP list_holdings.
    token = admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()[
        "token"
    ]
    (answer,) = _mcp_call(live_server.url, token, [("list_holdings", {"account": "assets.plan"})])
    _no_exponent(json.dumps(answer))
    (top,) = [p for p in answer["accounts"][0]["top"] if p["symbol"] == tiny]
    assert (top["quantity"], top["price"]) == ("0.0000000001", "0.0000001")


def test_a_refusal_names_a_tiny_quantity_in_plain_digits() -> None:
    """An error message spells a quantity as the answers do."""
    from datetime import UTC, date, datetime

    from purser.core import holdings as core

    def event(n: int, kind: str, quantity: str) -> core.Event:
        return core.Event(
            id=uuid.UUID(int=n),
            occurred_on=date(2024, 1, n),
            created_at=datetime(2024, 1, 1, tzinfo=UTC),
            kind=kind,
            quantity=Decimal(quantity),
            price=Decimal("1"),
        )

    with pytest.raises(core.NegativeQuantity) as raised:
        core.quantity_timeline([event(1, "buy", "1.0000000000"), event(2, "sell", "1.0000000001")])
    assert "-0.0000000001 shares" in str(raised.value)
    assert "E-" not in str(raised.value)
