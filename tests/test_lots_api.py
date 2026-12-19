"""REST surface of lots, captures and awards (issue #393, decision 107):
scopes, reference redaction for agent tokens, the dry-run / expect_hash
contract, conflicts as 409s, lot-allocated events and realized gains.
Synthetic fixtures only."""

import uuid
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import db
from purser.models import Account, AuditLog, Connection
from tests.conftest import now, today


def _as_of() -> date:
    return today() - timedelta(days=15)


def _headers(client: TestClient, scopes: list[str]) -> dict[str, str]:
    resp = client.post("/tokens", json={"name": f"t-{uuid.uuid4().hex[:6]}", "scopes": scopes})
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


@pytest.fixture
def broker(admin_client: TestClient) -> str:
    resp = admin_client.post(
        "/accounts", json={"name": "Plan", "type": "brokerage", "path": "assets.plan"}
    )
    assert resp.status_code == 201, resp.text
    account = resp.json()["id"]
    resp = admin_client.patch(f"/accounts/{account}", json={"holdings_source": "manual"})
    assert resp.status_code == 200, resp.text
    return account


def _body(symbol: str, rows: list[dict], **kw: object) -> dict:
    return {
        "as_of": _as_of().isoformat(),
        "captured_at": now().isoformat(),
        "completeness": "complete",
        "source_note": "synthetic statement",
        "positions": [{"symbol": symbol, "lots": rows}],
        **kw,
    }


ROWS = [
    {
        "external_ref": "LOT-A",
        "acquired_on": "2023-02-06",
        "quantity": "12.5",
        "basis_per_share": "101.250000",
        "plan": "Monthly purchase",
        "acquisition": "plan_purchase",
    },
    {
        "external_ref": "LOT-B",
        "acquired_on": "2024-08-05",
        "quantity": "3",
        "plan": "Matching award",
        "acquisition": "rsu_vest",
    },
    {
        "external_ref": "LOT-C",
        "acquired_on": "2024-08-05",
        "quantity": "4",
        "plan": "Matching award",
        "acquisition": "rsu_vest",
        "cost_basis": "800.00",
    },
]


def _commit(client: TestClient, account: str, body: dict, headers=None) -> dict:
    preview = client.post(f"/accounts/{account}/lot-captures", json=body, headers=headers)
    assert preview.status_code == 200, preview.text
    commit = client.post(
        f"/accounts/{account}/lot-captures",
        json={**body, "dry_run": False, "expect_hash": preview.json()["plan_hash"]},
        headers=headers,
    )
    assert commit.status_code == 200, commit.text
    return commit.json()


def test_capture_end_to_end_and_redaction(admin_client: TestClient, broker: str) -> None:
    writer = _headers(admin_client, ["read", "write"])
    reader = _headers(admin_client, ["read"])
    body = _body("ACME", ROWS)
    # A read token cannot capture, even a dry run.
    assert (
        admin_client.post(f"/accounts/{broker}/lot-captures", json=body, headers=reader).status_code
        == 403
    )
    preview = admin_client.post(f"/accounts/{broker}/lot-captures", json=body, headers=writer)
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    assert plan["dry_run"] and plan["conflicts"] == 0
    assert [c["kind"] for c in plan["symbols"][0]["changes"]].count("new_lot") == 3
    # A commit needs the hash.
    no_hash = admin_client.post(
        f"/accounts/{broker}/lot-captures", json={**body, "dry_run": False}, headers=writer
    )
    assert no_hash.status_code == 422
    done = _commit(admin_client, broker, body, writer)
    assert done["applied"] and len(done["created_lots"]) == 3
    again = admin_client.post(
        f"/accounts/{broker}/lot-captures",
        json={**body, "dry_run": False, "expect_hash": "stale"},
        headers=writer,
    )
    assert again.status_code == 200 and again.json()["retry"] is True

    positions = admin_client.get(f"/accounts/{broker}/positions", headers=reader).json()
    [acme] = positions
    assert acme["quantity"] == "19.5000000000" and acme["tracks_lots"]
    assert acme["cost_basis"] is None  # LOT-B has no basis
    assert acme["basis_unknown_quantity"] == "3.0000000000"
    page = admin_client.get(f"/positions/{acme['id']}/lots", headers=reader).json()
    assert page["summary"]["capture"]["as_of"] == _as_of().isoformat()
    assert page["total"] == 3
    # Agent tokens never see the references; the owner's session does.
    assert all(lot["external_ref"] is None and lot["external_ref_withheld"] for lot in page["lots"])
    mine = admin_client.get(f"/positions/{acme['id']}/lots").json()
    assert {lot["external_ref"] for lot in mine["lots"]} == {"LOT-A", "LOT-B", "LOT-C"}
    # Same-day, same-plan lots stay separate.
    assert sorted(lot["remaining"] for lot in mine["lots"]) == [
        "12.5000000000",
        "3.0000000000",
        "4.0000000000",
    ]


def test_allocated_sale_and_realized_gains(admin_client: TestClient, broker: str) -> None:
    writer = _headers(admin_client, ["read", "write"])
    _commit(admin_client, broker, _body("ACME", ROWS), writer)
    position = admin_client.get(f"/accounts/{broker}/positions").json()[0]
    # A transfer out still names its lots; a sale of shares all in lots
    # draws by the account's method (decision 370), tested below.
    refused = admin_client.post(
        f"/positions/{position['id']}/events",
        json={"kind": "transfer_out", "occurred_on": today().isoformat(), "quantity": "2"},
        headers=writer,
    )
    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "allocation_required"
    sold = admin_client.post(
        f"/positions/{position['id']}/events",
        json={
            "kind": "sell",
            "occurred_on": today().isoformat(),
            "quantity": "2",
            "price": "150",
            "proceeds_to": "none",
            "lots": [{"external_ref": "LOT-A", "quantity": "2"}],
        },
        headers=writer,
    )
    assert sold.status_code == 201, sold.text
    gains = admin_client.get(
        f"/accounts/{broker}/realized-gains", params={"year": today().year}, headers=writer
    ).json()
    assert gains["long"]["disposals"] == 1
    assert gains["long"]["proceeds"] == "300.0000"
    assert gains["long"]["cost_basis"] == "202.5000"
    assert gains["long"]["realized_gain"] == "97.5000"
    with db.get_sessionmaker()() as s:
        actions = set(s.execute(select(AuditLog.action)).scalars())
    assert {"capture.apply", "position.record"} <= actions


def test_conflicts_are_409(admin_client: TestClient, broker: str) -> None:
    _commit(admin_client, broker, _body("ACME", ROWS))
    later = (_as_of() + timedelta(days=2)).isoformat()
    body = _body("ACME", [ROWS[0]], as_of=later)
    preview = admin_client.post(f"/accounts/{broker}/lot-captures", json=body).json()
    assert {c["kind"] for c in preview["symbols"][0]["conflicts"]} == {"missing_from_capture"}
    resp = admin_client.post(
        f"/accounts/{broker}/lot-captures",
        json={**body, "dry_run": False, "expect_hash": preview["plan_hash"]},
    )
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "capture_conflicts"
    resp = admin_client.post(
        f"/accounts/{broker}/lot-captures",
        json={**body, "dry_run": False, "expect_hash": "not-the-hash"},
    )
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "preview_stale"


def test_awards_and_vest(admin_client: TestClient, broker: str) -> None:
    writer = _headers(admin_client, ["read", "write"])
    body = {
        "as_of": _as_of().isoformat(),
        "captured_at": now().isoformat(),
        "completeness": "complete",
        "awards": [
            {
                "grant_ref": "GRANT-1",
                "symbol": "ACME",
                "granted_on": "2024-03-01",
                "granted_quantity": "40",
                "schedule": [
                    {"vest_date": (_as_of() + timedelta(days=3)).isoformat(), "quantity": "10"},
                    {"vest_date": (today() + timedelta(days=200)).isoformat(), "quantity": "10"},
                ],
            }
        ],
    }
    preview = admin_client.post(f"/accounts/{broker}/award-captures", json=body, headers=writer)
    assert preview.status_code == 200, preview.text
    done = admin_client.post(
        f"/accounts/{broker}/award-captures",
        json={**body, "dry_run": False, "expect_hash": preview.json()["plan_hash"]},
        headers=writer,
    )
    assert done.status_code == 200 and done.json()["applied"], done.text
    listing = admin_client.get(f"/accounts/{broker}/awards", headers=writer).json()
    [award] = listing["awards"]
    assert award["grant_ref"] is None and award["grant_ref_withheld"]
    assert award["unvested_quantity"] == "20.0000000000"
    vest = {
        "vest_date": (_as_of() + timedelta(days=3)).isoformat(),
        "gross_quantity": "10",
        "withheld_quantity": "4",
        "fmv": "120",
    }
    missing = admin_client.post(
        f"/awards/{award['id']}/vests",
        json={k: v for k, v in vest.items() if k != "withheld_quantity"},
        headers=writer,
    )
    assert missing.status_code == 422 and "withheld_quantity" in missing.text
    # force_new_lot is retired (#911, decision 191): an unknown field.
    forced = admin_client.post(
        f"/awards/{award['id']}/vests", json={**vest, "force_new_lot": True}, headers=writer
    )
    assert forced.status_code == 422, forced.text
    assert [e["type"] for e in forced.json()["detail"]] == ["extra_forbidden"]
    assert admin_client.get(f"/accounts/{broker}/positions").json() == []
    dry = admin_client.post(
        f"/awards/{award['id']}/vests", json={**vest, "dry_run": True}, headers=writer
    )
    assert dry.status_code == 200 and dry.json()["dry_run"], dry.text
    assert admin_client.get(f"/accounts/{broker}/positions").json() == []
    first = admin_client.post(f"/awards/{award['id']}/vests", json=vest, headers=writer)
    assert first.status_code == 200, first.text
    assert first.json()["net_quantity"] == "6.0000000000"
    again = admin_client.post(f"/awards/{award['id']}/vests", json=vest, headers=writer)
    assert again.json()["already_recorded"] is True
    other = admin_client.post(
        f"/awards/{award['id']}/vests", json={**vest, "fmv": "121"}, headers=writer
    )
    assert other.status_code == 409 and other.json()["detail"]["code"] == "vest_conflict"
    [position] = admin_client.get(f"/accounts/{broker}/positions").json()
    assert position["quantity"] == "6.0000000000" and position["cost_basis"] == "720.0000"
    listing = admin_client.get(f"/accounts/{broker}/awards").json()
    assert listing["awards"][0]["unvested_quantity"] == "10.0000000000"
    assert listing["awards"][0]["grant_ref"] == "GRANT-1"  # the owner's session sees it


def test_a_buy_links_the_captured_lot_over_rest(admin_client: TestClient, broker: str) -> None:
    """POST /positions/{id}/events kind buy with link_lot (#639, decision
    167): refusals with their codes, the link on the event and on the lot."""
    bought_on = _as_of() - timedelta(days=4)
    row = {"external_ref": "LOT-P", "acquired_on": bought_on.isoformat(), "quantity": "4"}
    _commit(admin_client, broker, _body("SYNP", [row]))
    [position] = admin_client.get(f"/accounts/{broker}/positions").json()
    position_id = position["id"]
    buy = {
        "kind": "buy",
        "occurred_on": bought_on.isoformat(),
        "quantity": "4",
        "price": "25",
        "fees": "1",
        "funded_from": "cash",
    }
    # Unlinked, the purchase the capture already counted would put more
    # shares in lots than the position holds (decision 191: no other guard).
    beside = admin_client.post(f"/positions/{position_id}/events", json=buy)
    assert beside.status_code == 422, beside.text
    assert beside.json()["detail"]["code"] == "coverage"
    # force_new_lot is retired: an unknown field like any other.
    forced = admin_client.post(
        f"/positions/{position_id}/events", json={**buy, "force_new_lot": True}
    )
    assert forced.status_code == 422, forced.text
    assert [e["type"] for e in forced.json()["detail"]] == ["extra_forbidden"]
    [lot_id] = [x["id"] for x in admin_client.get(f"/positions/{position_id}/lots").json()["lots"]]
    wrong = admin_client.post(
        f"/positions/{position_id}/events", json={**buy, "link_lot": "LOT-P", "price": "30"}
    )
    assert wrong.status_code == 201, wrong.text  # no basis on the lot yet: it takes this one
    reversed_ = admin_client.post(
        f"/position-events/{wrong.json()['event']['id']}/reverse", json={}
    )
    assert reversed_.status_code == 200, reversed_.text
    # The reversal released the link and the basis the wrong buy filled
    # (#639 review): the right buy, at another price, fills it again.
    lot = admin_client.get(f"/lots/{lot_id}").json()
    assert lot["basis_per_share"] is None and lot["basis_source"] is None
    linked = admin_client.post(f"/positions/{position_id}/events", json={**buy, "link_lot": lot_id})
    assert linked.status_code == 201, linked.text
    event = linked.json()["event"]
    assert event["links_lot_id"] == lot_id
    assert linked.json()["position"]["quantity"] == "4.0000000000"
    lots = admin_client.get(f"/positions/{position_id}/lots").json()
    [lot] = lots["lots"]
    assert lot["linked_by"] == {
        "event_id": event["id"],
        "occurred_on": bought_on.isoformat(),
        "transaction_id": event["transaction_id"],
    }
    void = admin_client.post(f"/lots/{lot_id}/void", json={})
    assert void.status_code == 422 and void.json()["detail"]["code"] == "lot_linked_to_buy"
    again = admin_client.post(f"/positions/{position_id}/events", json={**buy, "link_lot": lot_id})
    assert again.status_code == 409 and again.json()["detail"]["code"] == "lot_linked"
    # A buy that opens a position's first lot says it starts lot tracking.
    resp = admin_client.post(
        f"/accounts/{broker}/positions",
        json={
            "symbol": "SYNQ",
            "quantity": "5",
            "as_of": (_as_of() - timedelta(days=9)).isoformat(),
        },
    )
    assert resp.status_code == 201, resp.text
    opened = admin_client.post(
        f"/positions/{resp.json()['id']}/events",
        json={**buy, "funded_from": "none", "lot": {"plan": "Plan B"}},
    )
    assert opened.status_code == 201, opened.text
    assert opened.json()["lot_tracking_started"] is True
    assert linked.json()["lot_tracking_started"] is False
    split = admin_client.post(
        f"/positions/{position_id}/events",
        json={
            "kind": "split",
            "occurred_on": today().isoformat(),
            "split_numerator": 2,
            "split_denominator": 1,
            "link_lot": lot_id,
        },
    )
    assert split.status_code == 422 and "link_lot" in split.text


def _response(request, status=200):
    assert request.status_code == status, request.text
    return request.json()


def _event(client, position, kind, day, quantity, **fields):
    return _response(
        client.post(
            f"/positions/{position}/events",
            json={
                "kind": kind,
                "occurred_on": day.isoformat(),
                **({"quantity": quantity} if quantity is not None else {}),
                **fields,
            },
        ),
        201,
    )["event"]


def test_lot_page_values_split_shares_and_terms(admin_client, broker, pinned_clock):
    from datetime import UTC, datetime
    from decimal import Decimal

    pinned_clock.set(datetime(2025, 2, 28, 12, tzinfo=UTC))
    acquired = date(2024, 2, 29)
    position = _response(
        admin_client.post(
            f"/accounts/{broker}/positions",
            json={"symbol": "XLOT", "as_of": acquired.isoformat(), "quantity": "2"},
        ),
        201,
    )["id"]
    _event(admin_client, position, "buy", acquired, "10", price="10", funded_from="none", lot={})
    _response(
        admin_client.post(
            "/prices", json={"symbol": "XLOT", "date": acquired.isoformat(), "close": "12"}
        ),
    )
    _event(
        admin_client,
        position,
        "split",
        acquired + timedelta(days=1),
        None,
        split_numerator=2,
        split_denominator=1,
    )
    _event(
        admin_client,
        position,
        "sell",
        today(),
        "6",
        price="8",
        lot_method="fifo",
        proceeds_to="none",
    )

    page = _response(admin_client.get(f"/positions/{position}/lots"))
    [lot] = page["lots"]
    assert Decimal(lot["remaining"]) == 14
    assert Decimal(lot["opened_quantity"]) == 10
    assert Decimal(lot["current_basis_per_share"]) == 5
    assert Decimal(lot["market_value"]) == 84
    assert Decimal(page["position"]["market_value"]) == 108
    assert Decimal(page["unallocated_value"]) == 24
    assert page["position"]["cost_basis"] is page["position"]["unrealized_gain"] is None
    assert lot["term"] == "short" and lot["long_on"] == "2025-03-01"

    reader = _headers(admin_client, ["read"])
    hidden = _response(
        admin_client.get(
            f"/lots/{lot['id']}?withhold=amount,description",
            headers=reader,
        )
    )
    for key in ("current_basis_per_share", "market_value", "gain_pct", "unrealized_gain"):
        assert hidden.get(key) is None
    assert hidden["opening"].get("price") is None
    assert hidden["disposition_rows"][0].get("price") is None
    assert hidden["disposition_rows"][0].get("proceeds") is None

    pinned_clock.advance(timedelta(days=1))
    lot = _response(admin_client.get(f"/lots/{lot['id']}"))
    assert lot["term"] == "long" and lot["long_on"] is None


def test_sale_count_and_terms_exclude_transfers_and_reversals(admin_client, broker):
    from decimal import Decimal

    acquired = today() - timedelta(days=500)
    position = _response(
        admin_client.post(
            f"/accounts/{broker}/positions",
            json={"symbol": "XTRD", "as_of": acquired.isoformat()},
        ),
        201,
    )["id"]
    for day in (acquired, acquired + timedelta(days=1)):
        _event(admin_client, position, "buy", day, "5", price="10", funded_from="none", lot={})
    _event(
        admin_client,
        position,
        "sell",
        today(),
        "6",
        price="13",
        lot_method="fifo",
        proceeds_to="none",
    )
    _event(admin_client, position, "transfer_out", today(), "1", lot_method="fifo")
    undone = _event(
        admin_client,
        position,
        "sell",
        today(),
        "1",
        price="20",
        lot_method="fifo",
        proceeds_to="none",
    )
    _response(admin_client.post(f"/position-events/{undone['id']}/reverse"))
    gains = _response(
        admin_client.get(
            f"/accounts/{broker}/realized-gains", params={"year": today().year, "symbol": "XTRD"}
        )
    )
    assert gains["sales"] == 1 and gains["long"]["disposals"] == 3
    assert Decimal(gains["long_sales"]["gain"]) == 18
    assert not gains["long_sales"]["incomplete"]

    simple = _response(
        admin_client.post(
            f"/accounts/{broker}/positions",
            json={
                "symbol": "XSIM",
                "as_of": acquired.isoformat(),
                "quantity": "2",
                "cost_basis": "20",
            },
        ),
        201,
    )["id"]
    _event(admin_client, simple, "sell", today(), "1", price="15", proceeds_to="none")
    gains = _response(
        admin_client.get(
            f"/accounts/{broker}/realized-gains", params={"year": today().year, "symbol": "XSIM"}
        )
    )
    assert gains["sales"] == 1
    assert gains["short_sales"] == gains["long_sales"] == {"gain": None, "incomplete": True}


def test_closed_lots_from_an_earlier_position_page_in_acquisition_order(admin_client, broker):
    earlier, sale, reopened = (today() - timedelta(days=days) for days in (20, 5, 3))
    path = f"/accounts/{broker}/positions"
    old = _response(
        admin_client.post(path, json={"symbol": "XRET", "as_of": earlier.isoformat()}), 201
    )["id"]
    _event(admin_client, old, "buy", earlier, "3", price="12", funded_from="none", lot={})
    _event(admin_client, old, "sell", sale, "3", price="14", lot_method="fifo", proceeds_to="none")
    _response(admin_client.patch(f"/positions/{old}", json={"closed": True}))
    assert _response(admin_client.get(f"/accounts/{broker}/holdings/summary"))["lines"] == []
    assert (
        _response(admin_client.get(path, params={"symbol": "xret", "include_closed": True}))[0][
            "id"
        ]
        == old
    )
    current = _response(
        admin_client.post(path, json={"symbol": "XRET", "as_of": reopened.isoformat()}), 201
    )["id"]
    _event(admin_client, current, "buy", reopened, "4", price="11", funded_from="none", lot={})

    url = f"/positions/{current}/lots"
    first = _response(admin_client.get(url, params={"show_closed": True, "limit": 1}))
    assert first["lots"][0]["position_id"] == old and first["lots"][0]["status"] == "closed"
    second = _response(
        admin_client.get(
            url, params={"show_closed": True, "limit": 1, "cursor": first["next_cursor"]}
        )
    )
    assert second["lots"][0]["position_id"] == current and second["next_cursor"] is None
    assert first["position"] == second["position"] and second["summary"]["open_lots"] == 1
    listing = _response(admin_client.get(f"/accounts/{broker}/holdings/summary"))
    assert listing["lines"][0]["open_lots"] == 1 and listing["unvested"] == []
    # A brokerage with a real feed mapping can switch while its manual snapshot is
    # still the latest. File-imported cash history remains ordinary ledger history.
    feed_start = today() - timedelta(days=15)
    with db.get_sessionmaker()() as session:
        account = session.get(Account, uuid.UUID(broker))
        assert account is not None
        conn = Connection(status="active")
        session.add(conn)
        session.flush()
        account.connection_id = conn.id
        account.external_id = "example-broker-feed"
        account.feed_start = feed_start
        session.commit()
    qif = "!Account\nNPlan\nTBank\n^\n!Type:Bank\n"
    for day in (feed_start - timedelta(days=1), feed_start + timedelta(days=1)):
        qif += f"D{day:%m/%d/%Y}\nT-5.00\nPExample fee\n^\n"
    _response(
        admin_client.post(
            "/import/qif", json={"account_map": {"Plan": "assets.plan"}, "content": qif}
        )
    )
    register = _response(admin_client.get("/transactions", params={"account": broker}))
    assert {row["date"] for row in register["items"]} >= {
        (feed_start - timedelta(days=1)).isoformat(),
        (feed_start + timedelta(days=1)).isoformat(),
    }
    _response(admin_client.patch(f"/accounts/{broker}", json={"holdings_source": "feed"}))
    stale = _response(admin_client.get(f"/accounts/{broker}/holdings/summary"))
    # Switched to the feed, the account keeps its lots and the line shows
    # them (#1324, decision 364).
    assert stale["lines"][0]["source"] == "manual" and stale["lines"][0]["open_lots"] == 1


def test_award_only_summary_is_outside_owned_totals_and_sums_same_day_ordinal_vests(
    admin_client, broker
):
    from decimal import Decimal

    endpoint = f"/accounts/{broker}/award-captures"
    vests_on = (today() + timedelta(days=3)).isoformat()
    body = {
        "as_of": today().isoformat(),
        "captured_at": now().isoformat(),
        "completeness": "complete",
        "awards": [
            {
                "grant_ref": "example-grant",
                "symbol": "XAWD",
                "granted_on": today().isoformat(),
                "granted_quantity": "50",
                "schedule": [
                    {"vest_date": vests_on, "quantity": "20", "ordinal": 1},
                    {"vest_date": vests_on, "quantity": "30", "ordinal": 2},
                ],
            }
        ],
    }
    preview = _response(admin_client.post(endpoint, json=body))
    _response(
        admin_client.post(
            endpoint, json={**body, "dry_run": False, "expect_hash": preview["plan_hash"]}
        )
    )
    _response(
        admin_client.post(
            "/prices", json={"symbol": "XAWD", "date": today().isoformat(), "close": "12"}
        ),
    )
    summary = _response(admin_client.get(f"/accounts/{broker}/holdings/summary"))
    portfolio = _response(admin_client.get("/holdings/portfolio"))
    line = next(a for a in portfolio["accounts"] if a["account_id"] == broker)
    for data in (summary, line):
        assert data["lines"] == [] and Decimal(data["total"]) == 0
        [award] = data["unvested"]
        assert award["symbol"] == "XAWD"
        assert Decimal(award["units"]) == Decimal(award["next_vest_units"]) == 50
        assert Decimal(award["next_vest_value"]) == 600 and award["next_vest_date"] == vests_on


def test_lot_opened_by_a_direct_vest_shows_the_recorded_vest(admin_client, broker):
    from decimal import Decimal

    acquired = today() - timedelta(days=2)
    position = _response(
        admin_client.post(
            f"/accounts/{broker}/positions",
            json={"symbol": "XVST", "as_of": acquired.isoformat()},
        ),
        201,
    )["id"]
    _event(
        admin_client,
        position,
        "vest",
        acquired,
        "6",
        price="12",
        gross_quantity="10",
        withheld_quantity="4",
    )
    [lot] = _response(admin_client.get(f"/positions/{position}/lots"))["lots"]
    endpoint = f"/lots/{lot['id']}"
    details = _response(admin_client.get(endpoint))
    assert details["opening"]["kind"] == "vest"
    assert details["vest"]["date"] == acquired.isoformat()
    assert {
        key: Decimal(details["vest"][key]) for key in ("gross", "withheld", "delivered", "price")
    } == {
        "gross": 10,
        "withheld": 4,
        "delivered": 6,
        "price": 12,
    }
    limited = _response(
        admin_client.get(
            endpoint, params={"withhold": "amount"}, headers=_headers(admin_client, ["read"])
        )
    )
    assert limited["vest"].get("price") is None
    assert Decimal(limited["vest"]["delivered"]) == 6


def test_a_description_symbol_has_no_position(admin_client, broker):
    """A feed holding named by a description (a plan fund) is no ticker, so
    no position can have it: asking for its positions lists none (#1324),
    and the holding page shows the feed's line."""
    path = f"/accounts/{broker}/positions"
    for params in (
        {"symbol": "TARGET 2045 TRUST"},
        {"symbol": "TARGET 2045 TRUST", "include_closed": True},
    ):
        assert _response(admin_client.get(path, params=params)) == []


def test_a_sale_names_no_lots_when_every_share_is_in_one(
    admin_client: TestClient, broker: str
) -> None:
    """Decision 370: the account's method (first in by default) draws a sale
    sent with neither `lot_method` nor `lots`; with shares outside every lot
    the sale must still name them."""
    writer = _headers(admin_client, ["read", "write"])
    _commit(admin_client, broker, _body("ACME", ROWS), writer)
    position = admin_client.get(f"/accounts/{broker}/positions").json()[0]
    sale = {
        "kind": "sell",
        "occurred_on": today().isoformat(),
        "quantity": "2",
        "price": "150",
        "proceeds_to": "none",
    }
    sold = admin_client.post(f"/positions/{position['id']}/events", json=sale, headers=writer)
    assert sold.status_code == 201, sold.text
    gains = admin_client.get(
        f"/accounts/{broker}/realized-gains", params={"year": today().year}, headers=writer
    ).json()
    assert gains["long"]["cost_basis"] == "202.5000"  # LOT-A, the oldest
    bought = admin_client.post(
        f"/positions/{position['id']}/events",
        json={
            "kind": "buy",
            "occurred_on": today().isoformat(),
            "quantity": "1",
            "price": "140",
            "unallocated": True,
        },
        headers=writer,
    )
    assert bought.status_code == 201, bought.text
    refused = admin_client.post(f"/positions/{position['id']}/events", json=sale, headers=writer)
    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "allocation_required"
