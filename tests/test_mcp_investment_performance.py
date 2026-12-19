"""investment_performance and its series through the real MCP transport
(issue #1344, decision 346): the same figures as REST, the response
budget, the bounded rows and the purser:// series. Synthetic ledgers."""

import json
from collections.abc import Iterator
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from purser import db
from tests.test_investment_performance import _ledger
from tests.test_mcp import LiveServer, _mcp_call

BUDGET = 1900  # characters of JSON: the < 500-token target (guardrail 6)


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def reader(admin_client: TestClient) -> str:
    with db.get_sessionmaker()() as session:
        _ledger(session)
    return str(
        admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()["token"]
    )


def test_the_tool_answers_what_rest_answers(
    live_server: LiveServer, reader: str, admin_client: TestClient
) -> None:
    (answer,) = _mcp_call(live_server.url, reader, [("investment_performance", {"period": "1y"})])
    rest = admin_client.get("/investments/performance", params={"period": "1y"}).json()
    # The same figures; the tool answers money in cents.
    for key in ("start_value", "end_value", "money_added", "gain", "income", "market_gain"):
        assert Decimal(answer["figures"][key]) == Decimal(rest["figures"][key])
    assert answer["figures"]["your_return"]["value"] == rest["figures"]["your_return"]["value"]
    assert [Decimal(s["amount"]) for s in answer["steps"]] == [
        Decimal(s["amount"]) for s in rest["steps"]
    ]
    assert answer["series_uri"].startswith("purser://investment-performance/all/")
    assert len(json.dumps(answer)) < BUDGET


def test_rows_are_bounded_and_the_series_reads(live_server: LiveServer, reader: str) -> None:
    (answer,) = _mcp_call(
        live_server.url, reader, [("investment_performance", {"period": "1y", "by": "holding"})]
    )
    assert answer["rows"][-1]["kind"] == "other"
    assert len(answer["rows"]) <= 12
    (series,) = _mcp_call(live_server.url, reader, [("read_series", {"uri": answer["series_uri"]})])
    assert series["days"][-1]["date"] == answer["period"]["end"]
    assert Decimal(series["days"][-1]["value"]) == Decimal(answer["figures"]["end_value"])


def test_an_unknown_scope_is_an_error(live_server: LiveServer, reader: str) -> None:
    (answer,) = _mcp_call(
        live_server.url, reader, [("investment_performance", {"account": "assets.nothing_here"})]
    )
    assert "error" in answer


def test_the_largest_answer_fits_its_bound(
    live_server: LiveServer, admin_client: TestClient
) -> None:
    """Ten accounts, two benchmarks with figures, a holding table folded to
    twelve rows: within the bound DESIGN §10 names (PERFORMANCE_MAX_CHARS),
    and the folded rows still add up."""
    from datetime import timedelta
    from decimal import Decimal

    from purser.mcp.tools_holdings import PERFORMANCE_MAX_CHARS
    from tests.conftest import today
    from tests.test_investment_performance import _provider_closes, _tiingo
    from tests.test_performance_flows import _account, _close, _flat, _position, _transfer

    _tiingo(admin_client)
    admin_client.put("/config", json={"price_benchmarks": ["QBENCH", "QTWO"]})
    with db.get_sessionmaker()() as session:
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "900000", today() - timedelta(days=500))
        for a in range(10):
            account = _account(session, f"Acct{a}")
            _transfer(session, checking, account, "10000", today() - timedelta(days=400))
            for p in range(2):
                symbol = f"QS{a}P{p}"
                _close(session, symbol, str(10 + a + p), today() - timedelta(days=450))
                _position(session, account, symbol, str(100 + a), today() - timedelta(days=390))
        _provider_closes(session, "QBENCH", 380, daily="1.0002")
        _provider_closes(session, "QTWO", 380, daily="1.0001")
        session.commit()
    token = str(
        admin_client.post("/tokens", json={"name": "r", "scopes": ["read"]}).json()["token"]
    )
    (answer,) = _mcp_call(
        live_server.url,
        token,
        [
            (
                "investment_performance",
                {"period": "1y", "by": "holding", "benchmark": ["QBENCH", "QTWO"]},
            )
        ],
    )
    assert len(answer["rows"]) == 12
    assert (
        answer["rows"][-2]["name"] == "Other holdings"
        and answer["rows"][-1]["name"] == "Cash and other"
    )
    assert all(b.get("return") for b in answer["benchmarks"])
    total = sum(Decimal(r["end_value"]) for r in answer["rows"])
    assert total == Decimal(answer["figures"]["end_value"])
    size = len(json.dumps(answer))
    assert size <= PERFORMANCE_MAX_CHARS, size
    (by_account,) = _mcp_call(
        live_server.url,
        token,
        [
            (
                "investment_performance",
                {"period": "1y", "by": "account", "benchmark": ["QBENCH", "QTWO"]},
            )
        ],
    )
    assert len(json.dumps(by_account)) <= PERFORMANCE_MAX_CHARS
    # By asset class (#1345 B3): every class and Unclassified, nine rows,
    # none folded, adding up, within the same bound.
    from purser.investments.allocation import CLASSES

    for a in range(8):
        for p in range(2):
            resp = admin_client.put(
                "/investments/allocation/mix",
                json={"symbol": f"QS{a}P{p}", "mix": {CLASSES[a]: "60", CLASSES[a - 1]: "40"}},
            )
            assert resp.status_code == 200, resp.text
    (by_class,) = _mcp_call(
        live_server.url,
        token,
        [
            (
                "investment_performance",
                {"period": "1y", "by": "asset_class", "benchmark": ["QBENCH", "QTWO"]},
            )
        ],
    )
    assert [r["key"] for r in by_class["rows"]] == [*CLASSES, "unclassified"]
    assert {r["kind"] for r in by_class["rows"]} == {"asset_class"}
    total = sum(Decimal(r["end_value"]) for r in by_class["rows"])
    assert total == Decimal(by_class["figures"]["end_value"])
    assert len(json.dumps(by_class)) <= PERFORMANCE_MAX_CHARS
    # The target mix beside a symbol (#1347, decision 374): an eight-class
    # target names eight legs, with the holding table, within the bound.
    etfs = {cls: f"QETF{n}" for n, cls in enumerate(CLASSES)}
    assert admin_client.put("/config", json={"price_class_benchmarks": etfs}).status_code == 200
    eight = {cls: "12.5" for cls in CLASSES}
    resp = admin_client.put("/investments/allocation/target", json={"mix": eight})
    assert resp.status_code == 200, resp.text
    with db.get_sessionmaker()() as session:
        for symbol in etfs.values():
            _provider_closes(session, symbol, 380, daily="1.0001")
        session.commit()
    (blended,) = _mcp_call(
        live_server.url,
        token,
        [
            (
                "investment_performance",
                {"period": "1y", "by": "holding", "benchmark": ["mix:target", "QBENCH"]},
            )
        ],
    )
    mix, _bench = blended["benchmarks"]
    assert len(mix["legs"]) == 8 and mix.get("return")
    assert len(json.dumps(blended)) <= PERFORMANCE_MAX_CHARS, len(json.dumps(blended))


def test_a_tax_type_scope_and_its_series(live_server: LiveServer, reader: str) -> None:
    (answer,) = _mcp_call(
        live_server.url,
        reader,
        [("investment_performance", {"period": "1y", "tax_treatment": "taxable"})],
    )
    assert answer["series_uri"].startswith("purser://investment-performance/tax:taxable/")
    (series,) = _mcp_call(live_server.url, reader, [("read_series", {"uri": answer["series_uri"]})])
    assert Decimal(series["days"][-1]["value"]) == Decimal(answer["figures"]["end_value"])
    (by_tax,) = _mcp_call(
        live_server.url,
        reader,
        [("investment_performance", {"period": "1y", "group": "brokerage", "by": "tax_treatment"})],
    )
    assert [r["key"] for r in by_tax["rows"]] == ["taxable"]


def test_the_series_uri_keeps_a_holdings_group_or_tax_type() -> None:
    from purser.mcp.resources import _performance_scope
    from purser.mcp.tools_holdings import performance_scope_uri

    uri = performance_scope_uri(None, "QHOLD", None, "2026-01-01", "2026-03-31", group="retirement")
    assert (
        uri
        == "purser://investment-performance/holding:group:retirement:QHOLD/2026-01-01_2026-03-31"
    )
    uri = performance_scope_uri(None, "QHOLD", "1y", None, None, tax_treatment="tax_free")
    assert uri == "purser://investment-performance/holding:tax:tax_free:QHOLD/1y"
    assert _performance_scope("holding:group:retirement:QHOLD") == {
        "group": "retirement",
        "symbol": "QHOLD",
    }
    assert _performance_scope("holding:tax:tax_free:QHOLD") == {
        "tax_treatment": "tax_free",
        "symbol": "QHOLD",
    }
    assert _performance_scope("holding:all:QHOLD") == {"account": None, "symbol": "QHOLD"}


def test_a_holding_in_a_group_and_its_series(live_server: LiveServer, reader: str) -> None:
    """The holding's series covers the group's accounts only, as the answer does."""
    from datetime import timedelta

    from purser import ledger
    from purser.models import Account
    from tests.conftest import today
    from tests.test_performance_flows import _position

    with db.get_sessionmaker()() as session:
        accounts = {a.name: a for a in session.query(Account).filter(Account.name.in_(["A", "B"]))}
        ledger.update_account(
            session, account_id=accounts["B"].id, investment_kind="roth_ira", actor_token_id=None
        )
        _position(session, accounts["B"], "QHOLD", "100", today() - timedelta(days=10))
        session.commit()
    (answer,) = _mcp_call(
        live_server.url,
        reader,
        [("investment_performance", {"period": "1y", "group": "brokerage", "symbol": "QHOLD"})],
    )
    assert "/holding:group:brokerage:QHOLD/" in answer["series_uri"]
    (series,) = _mcp_call(live_server.url, reader, [("read_series", {"uri": answer["series_uri"]})])
    assert Decimal(series["days"][-1]["value"]) == Decimal(answer["figures"]["end_value"])
    assert Decimal(answer["figures"]["end_value"]) == Decimal(3000)


def test_a_holding_answer_stays_in_budget_however_often_it_was_bought(
    live_server: LiveServer, admin_client: TestClient
) -> None:
    """A holding bought every week for two years (a dividend reinvested
    weekly, say): its answer is the holding's figures and the benchmark,
    never the list of days its count changed. Those are chart data, behind
    series_uri (review of #1344 D2)."""
    from datetime import timedelta

    from purser.mcp.tools_holdings import PERFORMANCE_MAX_CHARS
    from tests.conftest import today
    from tests.test_investment_performance import _provider_closes, _tiingo
    from tests.test_performance_flows import _account, _close, _event, _flat, _position, _transfer

    _tiingo(admin_client)
    with db.get_sessionmaker()() as session:
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "90000", today() - timedelta(days=800))
        broker = _account(session, "Broker")
        _transfer(session, checking, broker, "20000", today() - timedelta(days=760))
        _close(session, "QDRIP", "10", today() - timedelta(days=760))
        position = _position(session, broker, "QDRIP", "100", today() - timedelta(days=750))
        for week in range(104):
            _event(
                session,
                position,
                "buy",
                "1",
                today() - timedelta(days=740 - 7 * week),
                price=Decimal(10),
                funded_from="cash",
            )
        _provider_closes(session, "QDRIP", 760)
        _provider_closes(session, "QBENCH", 760)
        session.commit()
        path = broker.path
    token = str(
        admin_client.post("/tokens", json={"name": "r", "scopes": ["read"]}).json()["token"]
    )
    (answer,) = _mcp_call(
        live_server.url,
        token,
        [("investment_performance", {"symbol": "QDRIP", "account": path, "period": "all"})],
    )
    assert "changes" not in answer["holding"]
    assert answer["series_uri"].startswith("purser://investment-performance/holding:")
    assert len(json.dumps(answer)) < BUDGET <= PERFORMANCE_MAX_CHARS


def test_a_lots_figures_can_be_withheld(live_server: LiveServer, admin_client: TestClient) -> None:
    """A lot's own figures are one holding's amounts: a caller withholding
    amounts gets the lot without them, as from REST (second review of D2)."""
    from tests.test_investment_performance import TestLotReturns
    from tests.test_mcp import _mcp_raw_call

    with db.get_sessionmaker()() as session:
        position = TestLotReturns()._lots(admin_client, session)
    (lot,) = admin_client.get(f"/positions/{position}/lots").json()["lots"]
    token = str(
        admin_client.post("/tokens", json={"name": "r", "scopes": ["read"]}).json()["token"]
    )
    raw = _mcp_raw_call(
        live_server.url, token, "investment_performance", {"lot": lot["id"], "withhold": ["amount"]}
    )
    shown = raw.structured_content["lot"]
    for key in ("total_return", "benchmark_return", "unrealized_gain", "remaining_basis"):
        assert key not in shown, key
    assert "amount" in raw.structured_content["withheld"]
