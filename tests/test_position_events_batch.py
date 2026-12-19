"""An all-or-nothing batch of position events (issues #909 and #908,
decision 368): one transaction checked once as a whole, a dry run whose
``plan_hash`` binds the commit, an idempotent retry, vest items, and a
bounded answer. Synthetic data only."""

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, note, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select

from purser import db, ledger, networth
from purser.holdings import batch as event_batch
from purser.holdings import service
from purser.models import Account, HoldingsCapture, HoldingsSnapshot, Position, PositionEvent
from tests.conftest import now, today
from tests.test_holdings_cash import _feed_row, _weekday_before


def _headers(client: TestClient, scopes: list[str]) -> dict[str, str]:
    resp = client.post("/tokens", json={"name": f"t-{uuid.uuid4().hex[:6]}", "scopes": scopes})
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


def _symbol() -> str:
    return f"B{uuid.uuid4().hex[:8].upper()}"


@pytest.fixture
def broker(admin_client: TestClient) -> str:
    resp = admin_client.post(
        "/accounts",
        json={"name": "Plan", "type": "brokerage", "path": f"assets.b{uuid.uuid4().hex[:8]}"},
    )
    assert resp.status_code == 201, resp.text
    account = resp.json()["id"]
    resp = admin_client.patch(f"/accounts/{account}", json={"holdings_source": "manual"})
    assert resp.status_code == 200, resp.text
    return account


def _position(client: TestClient, account: str, symbol: str, **body: object) -> str:
    resp = client.post(f"/accounts/{account}/positions", json={"symbol": symbol, **body})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _batch(client: TestClient, position: str, body: dict, headers=None):  # type: ignore[no-untyped-def]
    return client.post(f"/positions/{position}/events/batch", json=body, headers=headers)


def _commit(client: TestClient, position: str, body: dict, headers=None) -> dict:  # type: ignore[no-untyped-def]
    dry = _batch(client, position, body, headers)
    assert dry.status_code == 200, dry.text
    assert dry.json()["dry_run"] and dry.json()["refused"] is None, dry.text
    done = _batch(
        client,
        position,
        {**body, "dry_run": False, "expect_hash": dry.json()["plan_hash"]},
        headers,
    )
    assert done.status_code == 200, done.text
    return dict(done.json())


def _events(client: TestClient, position: str) -> list[dict]:
    resp = client.get(f"/positions/{position}/events")
    assert resp.status_code == 200, resp.text
    return list(resp.json())


def _capture(client: TestClient, account: str, symbol: str, as_of: date) -> None:
    body = {
        "as_of": as_of.isoformat(),
        "captured_at": now().isoformat(),
        "completeness": "complete",
        "positions": [
            {
                "symbol": symbol,
                "lots": [
                    {
                        "acquired_on": (as_of - timedelta(days=150)).isoformat(),
                        "quantity": "60",
                        "basis_per_share": "40",
                    },
                    {
                        "acquired_on": (as_of - timedelta(days=90)).isoformat(),
                        "quantity": "40",
                        "basis_per_share": "45",
                    },
                ],
            }
        ],
    }
    preview = client.post(f"/accounts/{account}/lot-captures", json=body)
    assert preview.status_code == 200, preview.text
    done = client.post(
        f"/accounts/{account}/lot-captures",
        json={**body, "dry_run": False, "expect_hash": preview.json()["plan_hash"]},
    )
    assert done.status_code == 200 and done.json()["applied"], done.text


def test_history_behind_a_capture_908(admin_client: TestClient, broker: str) -> None:
    """#908: a buy before a capture is refused alone (its lot would push the
    capture day's lots past the count), but with the sale that emptied it,
    checked as a whole, the history goes in behind the capture."""
    symbol = _symbol()
    as_of = today() - timedelta(days=30)
    _capture(admin_client, broker, symbol, as_of)
    [position] = admin_client.get(f"/accounts/{broker}/positions").json()
    pid = position["id"]
    buy = {
        "kind": "buy",
        "occurred_on": (as_of - timedelta(days=400)).isoformat(),
        "quantity": "30",
        "price": "50",
    }
    alone = admin_client.post(f"/positions/{pid}/events", json=buy)
    assert alone.status_code == 422 and alone.json()["detail"]["code"] == "coverage", alone.text
    sell = {
        "kind": "sell",
        "occurred_on": (as_of - timedelta(days=200)).isoformat(),
        "quantity": "30",
        "price": "55",
        "proceeds_to": "none",
        "lot_method": "fifo",
    }
    before = len(_events(admin_client, pid))
    # Given out of date order: the batch applies its items by date.
    done = _commit(admin_client, pid, {"events": [sell, buy]})
    assert done["applied"] and not done["retry"]
    assert done["counts"] == {"buy": 1, "sell": 1}
    assert done["first_date"] == buy["occurred_on"] and done["last_date"] == sell["occurred_on"]
    assert done["lots_opened"] == 1 and done["dispositions"] == 1
    assert len(_events(admin_client, pid)) == before + 2
    [after] = admin_client.get(f"/accounts/{broker}/positions").json()
    assert after["quantity"] == "100.0000000000"
    year = date.fromisoformat(sell["occurred_on"]).year
    gains = admin_client.get(
        f"/accounts/{broker}/realized-gains", params={"year": year, "symbol": symbol}
    ).json()
    assert gains["sales"] == 1


def test_a_refusal_at_item_37_writes_nothing_909(admin_client: TestClient, broker: str) -> None:
    """#909: a refusal anywhere leaves nothing written and names the item."""
    pid = _position(admin_client, broker, _symbol())
    start = today() - timedelta(days=120)
    items: list[dict[str, Any]] = [
        {"kind": "buy", "occurred_on": (start + timedelta(days=i)).isoformat(), "quantity": "1"}
        for i in range(36)
    ]
    items.append(
        {
            "kind": "sell",
            "occurred_on": (start + timedelta(days=36)).isoformat(),
            "quantity": "50",
            "proceeds_to": "none",
        }
    )
    items += [
        {
            "kind": "buy",
            "occurred_on": (start + timedelta(days=37 + i)).isoformat(),
            "quantity": "1",
        }
        for i in range(3)
    ]
    dry = _batch(admin_client, pid, {"events": items})
    assert dry.status_code == 200, dry.text
    refused = dry.json()["refused"]
    assert refused["item"] == 36 and dry.json()["plan_hash"] is None
    assert refused["day"] == items[36]["occurred_on"]
    commit = _batch(admin_client, pid, {"events": items, "dry_run": False, "expect_hash": "x"})
    assert commit.status_code == 422, commit.text
    assert commit.json()["detail"]["item"] == 36
    assert _events(admin_client, pid) == []
    with db.get_sessionmaker()() as session:
        rows = session.execute(
            select(HoldingsCapture).where(HoldingsCapture.account_id == uuid.UUID(broker))
        ).all()
        assert rows == []


def test_dry_run_binds_the_commit_and_a_retry_is_a_no_op(
    admin_client: TestClient, broker: str
) -> None:
    pid = _position(admin_client, broker, _symbol())
    day = today() - timedelta(days=20)
    body = {
        "events": [
            {"kind": "set_quantity", "occurred_on": day.isoformat(), "quantity": "10"},
            {
                "kind": "buy",
                "occurred_on": (day + timedelta(days=1)).isoformat(),
                "quantity": "5",
                "price": "20",
            },
        ],
        "note": "statement history",
    }
    dry = _batch(admin_client, pid, body)
    assert dry.status_code == 200, dry.text
    again = _batch(admin_client, pid, body)
    assert again.json()["plan_hash"] == dry.json()["plan_hash"]
    # Something changed since the preview: the commit is refused.
    moved = admin_client.post(
        f"/positions/{pid}/events",
        json={
            "kind": "buy",
            "occurred_on": (day + timedelta(days=3)).isoformat(),
            "quantity": "1",
        },
    )
    assert moved.status_code == 201, moved.text
    stale = _batch(
        admin_client, pid, {**body, "dry_run": False, "expect_hash": dry.json()["plan_hash"]}
    )
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "preview_stale"
    assert stale.json()["detail"]["plan_hash"] != dry.json()["plan_hash"]
    done = _commit(admin_client, pid, body)
    count = len(_events(admin_client, pid))
    # The exact request again: the first result, nothing written.
    retry = _batch(admin_client, pid, {**body, "dry_run": False, "expect_hash": "whatever"})
    assert retry.status_code == 200, retry.text
    assert retry.json()["retry"] and retry.json()["capture_id"] == done["capture_id"]
    assert retry.json()["counts"] == done["counts"]
    assert len(_events(admin_client, pid)) == count
    # The same items with another note are another request.
    fresh = _batch(admin_client, pid, {**body, "note": "again on purpose"})
    assert fresh.status_code == 200 and not fresh.json()["retry"]
    listed = admin_client.get(f"/accounts/{broker}/captures", params={"kind": "events"}).json()
    assert [row["id"] for row in listed] == [done["capture_id"]]
    assert admin_client.get(f"/accounts/{broker}/captures", params={"kind": "lots"}).json() == []


def test_same_day_items_keep_their_order(admin_client: TestClient, broker: str) -> None:
    pid = _position(admin_client, broker, _symbol())
    day = (today() - timedelta(days=5)).isoformat()
    buy = {"kind": "buy", "occurred_on": day, "quantity": "10"}
    sell = {"kind": "sell", "occurred_on": day, "quantity": "10", "proceeds_to": "none"}
    refused = _batch(admin_client, pid, {"events": [sell, buy]}).json()["refused"]
    assert refused is not None and refused["item"] == 0
    done = _commit(admin_client, pid, {"events": [buy, sell]})
    assert done["counts"] == {"buy": 1, "sell": 1}
    # Newest first: the sale was recorded after the buy.
    assert [e["kind"] for e in _events(admin_client, pid)] == ["sell", "buy"]


def test_a_cash_probe_hit_names_the_item(admin_client: TestClient, broker: str) -> None:
    pid = _position(
        admin_client,
        broker,
        _symbol(),
        quantity="100",
        as_of=(today() - timedelta(days=40)).isoformat(),
    )
    trade = _weekday_before(12)
    with db.get_sessionmaker()() as session:
        account = session.get(Account, uuid.UUID(broker))
        feed = _feed_row(session, account, "250.00", trade + timedelta(days=1), "SOLD")
        session.commit()
    sell = {"kind": "sell", "occurred_on": trade.isoformat(), "quantity": "5", "price": "50"}
    early = {
        "kind": "sell",
        "occurred_on": (trade - timedelta(days=20)).isoformat(),
        "quantity": "1",
        "proceeds_to": "none",
    }
    dry = _batch(admin_client, pid, {"events": [sell, early]}).json()
    assert dry["refused"]["item"] == 0 and dry["refused"]["code"] == "cash_already_recorded"
    linked = {**sell, "transaction_id": str(feed.id)}
    done = _commit(admin_client, pid, {"events": [linked, early]})
    assert done["cash_linked"] == 1 and done["cash_posted"] == 0


def test_stock_plan_history_with_vests(admin_client: TestClient, broker: str) -> None:
    """#908's own case: an equity plan's vests, a purchase and a sale in one batch."""
    symbol = _symbol()
    vest_day = today() - timedelta(days=60)
    awards = {
        "as_of": (today() - timedelta(days=1)).isoformat(),
        "captured_at": now().isoformat(),
        "completeness": "complete",
        "awards": [
            {
                "grant_ref": f"GRANT-{uuid.uuid4().hex[:6]}",
                "symbol": symbol,
                "granted_on": (today() - timedelta(days=400)).isoformat(),
                "granted_quantity": "40",
                "schedule": [{"vest_date": vest_day.isoformat(), "quantity": "10"}],
            }
        ],
    }
    preview = admin_client.post(f"/accounts/{broker}/award-captures", json=awards)
    assert preview.status_code == 200, preview.text
    applied = admin_client.post(
        f"/accounts/{broker}/award-captures",
        json={**awards, "dry_run": False, "expect_hash": preview.json()["plan_hash"]},
    )
    assert applied.status_code == 200, applied.text
    [award] = admin_client.get(f"/accounts/{broker}/awards").json()["awards"]
    pid = _position(admin_client, broker, symbol)
    items = [
        {
            "kind": "vest",
            "occurred_on": vest_day.isoformat(),
            "award": award["id"],
            "gross_quantity": "10",
            "withheld_quantity": "4",
            "price": "120",
        },
        {
            "kind": "buy",
            "occurred_on": (vest_day + timedelta(days=10)).isoformat(),
            "quantity": "5",
            "price": "110",
            "lot": {"acquisition": "espp_purchase"},
        },
        {
            "kind": "sell",
            "occurred_on": (vest_day + timedelta(days=30)).isoformat(),
            "quantity": "3",
            "price": "130",
            "proceeds_to": "none",
            "lot_method": "fifo",
        },
    ]
    done = _commit(admin_client, pid, {"events": items})
    assert done["vests"] == 1 and done["counts"] == {"vest": 1, "buy": 1, "sell": 1}
    [position] = admin_client.get(f"/accounts/{broker}/positions").json()
    assert position["quantity"] == "8.0000000000"
    [after] = admin_client.get(f"/accounts/{broker}/awards").json()["awards"]
    assert Decimal(after["unvested_quantity"]) == 0  # its one scheduled vest is recorded


def test_the_answer_is_bounded_and_paged(admin_client: TestClient, broker: str) -> None:
    pid = _position(admin_client, broker, _symbol())
    start = today() - timedelta(days=200)
    items = [
        {"kind": "buy", "occurred_on": (start + timedelta(days=i)).isoformat(), "quantity": "1"}
        for i in range(120)
    ]
    dry = _batch(admin_client, pid, {"events": items}).json()
    assert "detail" not in dry or not dry["detail"]
    page = _batch(admin_client, pid, {"events": items, "detail_offset": 50}).json()
    assert [d["item"] for d in page["detail"]] == list(range(50, 100))
    assert page["next_detail_offset"] == 100
    assert page["plan_hash"] == dry["plan_hash"]
    too_many = _batch(admin_client, pid, {"events": items * 5})
    assert too_many.status_code == 422


def test_scopes(admin_client: TestClient, broker: str) -> None:
    pid = _position(admin_client, broker, _symbol())
    body = {"events": [{"kind": "buy", "occurred_on": today().isoformat(), "quantity": "1"}]}
    reader = _headers(admin_client, ["read"])
    assert _batch(admin_client, pid, body, reader).status_code == 403
    writer = _headers(admin_client, ["read", "write"])
    assert _batch(admin_client, pid, body, writer).status_code == 200


def test_a_feed_account_takes_no_batch(admin_client: TestClient) -> None:
    resp = admin_client.post(
        "/accounts",
        json={"name": "Feed", "type": "brokerage", "path": f"assets.f{uuid.uuid4().hex[:8]}"},
    )
    account = resp.json()["id"]
    with db.get_sessionmaker()() as session:
        position = Position(account_id=uuid.UUID(account), symbol=_symbol(), opened_on=today())
        session.add(position)
        session.commit()
        pid = str(position.id)
    body = {"events": [{"kind": "buy", "occurred_on": today().isoformat(), "quantity": "1"}]}
    resp = _batch(admin_client, pid, body)
    assert resp.status_code == 422 and "feed" in resp.text


# ---------------------------------------------------------------------------
# The batch equals the calls one by one (Hypothesis, real Postgres)
# ---------------------------------------------------------------------------

_SETTINGS = settings(
    max_examples=15,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


@st.composite
def histories(draw: st.DrawFn) -> list[tuple[int, str, Decimal, Decimal | None]]:
    """(day offset, kind, quantity, price) in date order, each valid when
    recorded one by one: a sale never takes more than is held."""
    n = draw(st.integers(min_value=1, max_value=6))
    offsets = sorted(draw(st.lists(st.integers(0, 40), min_size=n, max_size=n)))
    held = Decimal(0)
    out: list[tuple[int, str, Decimal, Decimal | None]] = []
    for offset in offsets:
        kind = draw(st.sampled_from(["buy", "sell", "set_quantity"] if held else ["buy"]))
        price = draw(st.one_of(st.none(), st.sampled_from([Decimal("10"), Decimal("12.5")])))
        if kind == "sell":
            quantity = draw(st.sampled_from([held, (held / 2).quantize(Decimal("0.0001"))]))
            if quantity <= 0:
                kind, quantity = "buy", Decimal(1)
        else:
            quantity = draw(st.sampled_from([Decimal(1), Decimal("2.5"), Decimal(7)]))
        held = (
            quantity
            if kind == "set_quantity"
            else held + (quantity if kind == "buy" else -quantity)
        )
        out.append((offset, kind, quantity, price if kind != "set_quantity" else None))
    return out


def _manual_position(session, symbol: str):  # type: ignore[no-untyped-def]
    account = ledger.create_account(
        session,
        name="Plan",
        type_="brokerage",
        path=f"assets.prop_{uuid.uuid4().hex[:10]}",
        actor_token_id=None,
    )
    ledger.update_account(
        session, account_id=account.id, holdings_source="manual", actor_token_id=None
    )
    return service.create_position(session, account_ref=str(account.id), symbol=symbol, token=None)


def _fields(kind: str, quantity: Decimal, price: Decimal | None) -> dict[str, Any]:
    fields: dict[str, Any] = {"kind": kind, "quantity": quantity}
    if price is not None:
        fields["price"] = price
    if kind == "sell":
        fields["proceeds_to"] = "cash" if price is not None else "none"
    if kind == "buy" and price is not None:
        fields["funded_from"] = "cash"
    return fields


@_SETTINGS
@given(histories())
def test_a_batch_equals_the_calls_one_by_one(
    migrated_engine: Engine, history: list[tuple[int, str, Decimal, Decimal | None]]
) -> None:
    note(repr(history))
    start = today() - timedelta(days=50)
    with db.get_sessionmaker()() as session:
        symbol = f"P{uuid.uuid4().hex[:8].upper()}"
        one = _manual_position(session, symbol)
        for offset, kind, quantity, price in history:
            service.record_event(
                session,
                position_id=one.id,
                occurred_on=start + timedelta(days=offset),
                token=None,
                **_fields(kind, quantity, price),
            )
        whole = _manual_position(session, symbol)
        items = tuple(
            event_batch.BatchItem(
                occurred_on=start + timedelta(days=offset), **_fields(kind, quantity, price)
            )
            for offset, kind, quantity, price in history
        )
        request = event_batch.BatchIn(account=str(whole.account_id), symbol=symbol, items=items)
        dry = event_batch.record(session, request, token=None)
        assert dry.refusal is None and dry.plan_hash is not None
        outcome = event_batch.record(
            session, request, dry_run=False, expect_hash=dry.plan_hash, token=None
        )
        assert outcome.applied and outcome.plan_hash == dry.plan_hash

        def shape(position_id: uuid.UUID) -> dict[str, Any]:
            events = [
                (e.occurred_on, e.kind, e.quantity, e.price, e.proceeds_to, e.funded_from)
                for e in session.execute(
                    select(PositionEvent)
                    .where(PositionEvent.position_id == position_id)
                    .order_by(PositionEvent.occurred_on, PositionEvent.created_at)
                ).scalars()
            ]
            rows = [
                (r.as_of, r.quantity, r.cost_basis, r.market_value, r.in_transit)
                for r in session.execute(
                    select(HoldingsSnapshot)
                    .where(HoldingsSnapshot.position_id == position_id)
                    .order_by(HoldingsSnapshot.as_of)
                ).scalars()
            ]
            position = service.get_position(session, position_id)
            state = service.position_state(session, position, stale_days=7)
            cash = networth.reported_balances(session, [position.account_id])[
                position.account_id
            ].postings
            return {
                "events": events,
                "rows": rows,
                "state": (state.quantity, state.cost_basis),
                "cash": cash,
            }

        assert shape(one.id) == shape(whole.id)
        session.rollback()


def test_the_mcp_tool_is_bounded(admin_client: TestClient, broker: str) -> None:
    """``record_position_events``: the dry run's answer stays small for a
    large batch, and the commit needs the hash."""
    from tests.test_mcp import LiveServer, _mcp_call

    symbol = _symbol()
    _position(admin_client, broker, symbol)
    token = admin_client.post(
        "/tokens", json={"name": "agent", "scopes": ["read", "write"]}
    ).json()["token"]
    path = admin_client.get(f"/accounts/{broker}").json()["path"]
    start = today() - timedelta(days=300)
    events = [
        {"kind": "buy", "occurred_on": (start + timedelta(days=i)).isoformat(), "quantity": "1"}
        for i in range(250)
    ]
    server = LiveServer()
    server.start()
    try:
        args = {"account": path, "symbol": symbol, "events": events}
        [dry] = _mcp_call(server.url, token, [("record_position_events", args)])
        assert dry["dry_run"] and dry["plan_hash"], dry
        assert len(json.dumps(dry)) <= 6000
        [done] = _mcp_call(
            server.url,
            token,
            [
                (
                    "record_position_events",
                    {**args, "dry_run": False, "expect_hash": dry["plan_hash"]},
                )
            ],
        )
        assert done["applied"] and done["counts"] == {"buy": 250}
    finally:
        server.stop()


def test_a_retry_after_the_position_closed_answers_the_first_commit(
    admin_client: TestClient, broker: str
) -> None:
    """The earlier commit is looked up before the position's state is
    checked: a closed position still answers its retry."""
    pid = _position(admin_client, broker, _symbol())
    day = today() - timedelta(days=9)
    body = {
        "events": [
            {"kind": "buy", "occurred_on": day.isoformat(), "quantity": "2"},
            {
                "kind": "sell",
                "occurred_on": (day + timedelta(days=2)).isoformat(),
                "quantity": "2",
                "proceeds_to": "none",
            },
        ]
    }
    done = _commit(admin_client, pid, body)
    closed = admin_client.patch(f"/positions/{pid}", json={"closed": True})
    assert closed.status_code == 200, closed.text
    retry = _batch(admin_client, pid, {**body, "dry_run": False, "expect_hash": "x"})
    assert retry.status_code == 200, retry.text
    assert retry.json()["retry"] and retry.json()["capture_id"] == done["capture_id"]


def test_another_positions_commit_is_never_its_answer(
    admin_client: TestClient, broker: str
) -> None:
    """The same events for the symbol's next position are a new batch."""
    symbol = _symbol()
    first = _position(admin_client, broker, symbol)
    day = today() - timedelta(days=30)
    body = {
        "events": [
            {"kind": "buy", "occurred_on": day.isoformat(), "quantity": "2"},
            {
                "kind": "sell",
                "occurred_on": (day + timedelta(days=1)).isoformat(),
                "quantity": "2",
                "proceeds_to": "none",
            },
        ]
    }
    done = _commit(admin_client, first, body)
    assert admin_client.patch(f"/positions/{first}", json={"closed": True}).status_code == 200
    second = _position(admin_client, broker, symbol)
    later = {
        "events": [
            {"kind": "buy", "occurred_on": (day + timedelta(days=10)).isoformat(), "quantity": "2"},
            {
                "kind": "sell",
                "occurred_on": (day + timedelta(days=11)).isoformat(),
                "quantity": "2",
                "proceeds_to": "none",
            },
        ]
    }
    _commit(admin_client, second, later)
    # The first batch's exact request, sent to the second position.
    dry = _batch(admin_client, second, body).json()
    assert not dry["retry"] and dry["position_id"] == second
    assert dry["capture_id"] is None and done["capture_id"]


def test_a_vest_conflict_in_a_batch_is_a_409(admin_client: TestClient, broker: str) -> None:
    symbol = _symbol()
    vest_day = today() - timedelta(days=40)
    awards = {
        "as_of": (today() - timedelta(days=1)).isoformat(),
        "captured_at": now().isoformat(),
        "completeness": "complete",
        "awards": [
            {
                "grant_ref": f"GRANT-{uuid.uuid4().hex[:6]}",
                "symbol": symbol,
                "granted_on": (today() - timedelta(days=400)).isoformat(),
                "granted_quantity": "40",
                "schedule": [{"vest_date": vest_day.isoformat(), "quantity": "10"}],
            }
        ],
    }
    preview = admin_client.post(f"/accounts/{broker}/award-captures", json=awards)
    admin_client.post(
        f"/accounts/{broker}/award-captures",
        json={**awards, "dry_run": False, "expect_hash": preview.json()["plan_hash"]},
    )
    [award] = admin_client.get(f"/accounts/{broker}/awards").json()["awards"]
    pid = _position(admin_client, broker, symbol)
    vest = {
        "kind": "vest",
        "occurred_on": vest_day.isoformat(),
        "award": award["id"],
        "gross_quantity": "10",
        "withheld_quantity": "4",
        "price": "120",
    }
    _commit(admin_client, pid, {"events": [vest]})
    other = {**vest, "price": "121"}
    resp = _batch(admin_client, pid, {"events": [other], "dry_run": False, "expect_hash": "x"})
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "vest_conflict" and resp.json()["detail"]["item"] == 0


def test_the_mcp_answer_fits_its_bound_at_its_worst(admin_client: TestClient, broker: str) -> None:
    """A refused dry run with a full detail page and a long refusal: the
    answer stays within DESIGN §10's 6,000 characters."""
    from tests.test_mcp import LiveServer

    symbol = _symbol()
    _position(admin_client, broker, symbol)
    token = admin_client.post(
        "/tokens", json={"name": "agent", "scopes": ["read", "write"]}
    ).json()["token"]
    path = admin_client.get(f"/accounts/{broker}").json()["path"]
    start = today() - timedelta(days=300)
    events: list[dict[str, Any]] = [
        {
            "kind": "buy",
            "occurred_on": (start + timedelta(days=i)).isoformat(),
            "quantity": "1234567.1234567891",
            "price": "1234.5678901234",
            "lot": {"acquisition": "espp_purchase"},
        }
        for i in range(60)
    ]
    # A buy linking a lot that is not there: a long refusal at the end.
    events.append(
        {
            "kind": "buy",
            "occurred_on": (start + timedelta(days=61)).isoformat(),
            "quantity": "1",
            "link_lot": "NO-SUCH-LOT-" + "X" * 180,
        }
    )
    from tests.test_privacy import _call_all

    server = LiveServer()
    server.start()
    try:
        args = {"account": path, "symbol": symbol, "events": events, "detail_offset": 0}
        [answer] = _call_all(server.url, token, [("record_position_events", args)])
        dry = answer["structured"]
        assert dry["refused"] is not None, dry
        headline = answer["text"][0]
        assert dry["refused"]["message"] not in headline and len(headline) <= 300
        assert len(json.dumps(dry)) + len(headline) <= 6000
    finally:
        server.stop()
