"""Ask your agent on the performance views (#1344 E, decisions 283 and 331):
the ``figure`` and ``performance_breakdown`` kinds and the investment
performance chart, against a synthetic ledger. Every figure the agent is
given is the performance service's, figured again when the request is sent,
never what the page showed."""

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from purser import db
from purser.holdings import service
from purser.models import Account
from tests.test_agent_requests import QUEUE, token
from tests.test_investment_performance import (
    _ago,
    _ledger,
    _provider_closes,
    _tiingo,
)
from tests.test_performance_flows import _account, _close, _flat, _position, _transfer

D = Decimal


@pytest.fixture
def session(admin_client: TestClient) -> Iterator[Session]:
    with db.get_sessionmaker()() as s:
        yield s


def _ask(client: TestClient, *anchors: dict[str, Any], status: int = 201) -> dict[str, Any]:
    response = client.post(
        QUEUE,
        json={
            "mode": "question",
            "text": "Why is it this?",
            "anchors": list(anchors),
            "view": {
                "route": "/investments",
                "filters": {"tab": "performance", "period": "1y", "columns": "performance"},
            },
        },
    )
    assert response.status_code == status, response.text
    return response.json()


def _performance(client: TestClient, **params: Any) -> dict[str, Any]:
    response = client.get("/investments/performance", params=params)
    assert response.status_code == 200, response.text
    return response.json()


class TestFigure:
    def test_the_agent_gets_the_servers_figure_not_the_pages(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _b = _ledger(session)
        shown = _performance(admin_client, period="1y")["figures"]["gain"]
        assert D(shown) == D(40)
        # A dividend lands after the page read: the page's tile is stale.
        account = session.get(Account, a)
        assert account is not None
        _flat(session, account, "income.dividends", "10", _ago(2))
        session.commit()
        request = _ask(
            admin_client,
            {"kind": "figure", "figure": "your_gain", "period": "1y", "label": "Your gain · +$40"},
        )
        (anchor,) = request["anchors"]
        server = _performance(admin_client, period="1y")
        assert D(server["figures"]["gain"]) == D(50)
        assert anchor["label"] == (
            f"Your gain · 50.00 · All investment accounts · "
            f"{server['period']['start']} to {server['period']['end']}"
        )
        assert '"value": "50.00"' in request["prompt"]
        assert "+$40" not in request["prompt"]
        assert (
            "Start with: investment_performance, list_holdings, list_lots, realized_gains"
            in (request["prompt"])
        )
        # The view rides with the pick.
        assert '"columns": "performance"' in request["prompt"]

    def test_return_figures_and_a_benchmark_without_a_provider(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _ledger(session)
        server = _performance(admin_client, period="1y", benchmark="QBENCH")
        request = _ask(
            admin_client,
            {"kind": "figure", "figure": "your_return", "benchmark": ["QBENCH"]},
            {"kind": "figure", "figure": "benchmark_return", "benchmark": ["QBENCH"]},
            {"kind": "figure", "figure": "investment_return", "benchmark": []},
        )
        mine, bench, chain = request["anchors"]
        assert mine["label"].startswith(
            f"Your return · {server['figures']['your_return']['value']}%"
        )
        # No provider: no figure, and the reason says why.
        assert bench["label"].startswith("Benchmark return (QBENCH) · All investment accounts")
        assert '"reason": "no_provider"' in request["prompt"]
        assert chain["label"].startswith("Investment return · ")
        assert '"compared_with": ["QBENCH"]' in request["prompt"]

    def test_a_holdings_figures(self, admin_client: TestClient, session: Session) -> None:
        a, _b = _ledger(session)
        server = _performance(admin_client, account=str(a), symbol="QHOLD", period="all")
        request = _ask(
            admin_client,
            {
                "kind": "figure",
                "figure": "gain_on_holding",
                "account_id": str(a),
                "symbol": "qhold",
                "period": "all",
            },
            {
                "kind": "figure",
                "figure": "your_return",
                "account_id": str(a),
                "symbol": "QHOLD",
                "period": "all",
            },
        )
        gain, rate = request["anchors"]
        assert gain["label"].startswith(
            f"Your gain on it · {D(server['holding']['gain_on_it']):.2f} · QHOLD in assets.a_"
        )
        assert rate["label"].startswith("Your return · ")

    def test_a_lots_figures_are_withheld_with_amounts(
        self, admin_client: TestClient, session: Session
    ) -> None:
        _tiingo(admin_client)
        checking = _account(session, "Checking", "checking")
        _flat(session, checking, "income.salary", "50000", _ago(200))
        broker = _account(session, "Broker")
        _transfer(session, checking, broker, "5000", _ago(150))
        _close(session, "QLOT", "100", _ago(120))
        position = _position(session, broker, "QLOT", "0", _ago(119))
        service.record_event(
            session,
            position_id=position,
            kind="buy",
            occurred_on=_ago(100),
            quantity=D(10),
            price=D(100),
            funded_from="cash",
            lot=service.LotSpec(),
            token=None,
        )
        _provider_closes(session, "QLOT", 110, daily="1.001", close="100")
        _provider_closes(session, "QBENCH", 110)
        session.commit()
        lot_id = admin_client.get(f"/positions/{position}/lots").json()["lots"][0]["id"]
        server = _performance(admin_client, lot=lot_id)
        total = server["lot"]["total_return"]["value"]
        assert total is not None and D(total) > 0
        request = _ask(
            admin_client,
            {"kind": "figure", "figure": "lot_return", "lot_id": lot_id},
            {"kind": "figure", "figure": "benchmark_return", "lot_id": lot_id},
        )
        mine, bench = request["anchors"]
        assert mine["label"].startswith(f"Lot total return · {total}% · QLOT lot in assets.broker_")
        assert bench["label"].startswith("Benchmark return (QBENCH) · 0.00%")
        reader, _ = token(admin_client, "read")
        response = admin_client.post(
            f"{QUEUE}/{request['id']}/claim?withhold=amount", headers=reader
        )
        assert response.status_code == 200, response.text
        claimed = response.json()
        assert f"{total}%" not in claimed["prompt"]
        assert claimed["anchors"][0]["label"].startswith("Lot total return · QLOT lot in")

    @pytest.mark.parametrize(
        ("anchor", "message"),
        [
            ({"figure": "lot_return"}, "lot_return is a lot's figure"),
            ({"figure": "gain_on_holding"}, "gain_on_holding needs a holding"),
            ({"figure": "your_gain", "group": "retirement", "account_id": "A"}, "its own scope"),
            ({"figure": "your_gain", "end": "2999-01-01"}, "end cannot be after today"),
            ({"figure": "your_gain", "symbol": "QNONE"}, "not held"),
            ({"figure": "benchmark_return", "benchmark": []}, "needs a benchmark"),
        ],
    )
    def test_bad_figures_are_refused(
        self,
        admin_client: TestClient,
        session: Session,
        anchor: dict[str, Any],
        message: str,
    ) -> None:
        a, _b = _ledger(session)
        if anchor.get("account_id") == "A":
            anchor = {**anchor, "account_id": str(a)}
        response = _ask(admin_client, {"kind": "figure", **anchor}, status=422)
        assert message in response["detail"]

    @pytest.mark.parametrize(
        "anchor",
        [
            {"figure": "your_worth"},
            {"figure": "your_gain", "period": "2w"},
            {"figure": "your_gain", "group": "college"},
            {"figure": "your_gain", "benchmark": ["QA", "QB", "QC"]},
            {"figure": "your_gain", "value": "40.00"},
        ],
    )
    def test_malformed_figures_are_refused(
        self, admin_client: TestClient, anchor: dict[str, Any]
    ) -> None:
        _ask(admin_client, {"kind": "figure", **anchor}, status=422)


class TestBreakdown:
    def test_the_table_a_row_and_a_step(self, admin_client: TestClient, session: Session) -> None:
        a, _b = _ledger(session)
        server = _performance(admin_client, period="1y", breakdown="account")
        row = next(r for r in server["rows"] if r["key"] == str(a))
        request = _ask(
            admin_client,
            {"kind": "performance_breakdown", "by": "account"},
            {"kind": "performance_breakdown", "by": "account", "row": str(a)},
            {"kind": "performance_breakdown", "by": "steps", "row": "income"},
        )
        table, one, step = request["anchors"]
        dates = f"{server['period']['start']} to {server['period']['end']}"
        assert table["label"] == f"By account · All investment accounts · {dates}"
        assert one["label"] == f"A · By account · All investment accounts · {dates}"
        assert f'"gain": "{D(row["gain"]):.2f}"' in request["prompt"]
        assert step["label"] == (
            f"Dividends and other income · 40.00 · Where the change came from · "
            f"All investment accounts · {dates}"
        )
        assert "Start with: investment_performance, list_holdings" in request["prompt"]

    def test_a_holding_row(self, admin_client: TestClient, session: Session) -> None:
        _ledger(session)
        request = _ask(
            admin_client, {"kind": "performance_breakdown", "by": "holding", "row": "QHOLD"}
        )
        assert request["anchors"][0]["label"].startswith("QHOLD · By holding · ")

    def test_an_asset_class_row(self, admin_client: TestClient, session: Session) -> None:
        _ledger(session)
        resp = admin_client.put(
            "/investments/allocation/mix",
            json={"symbol": "QHOLD", "mix": {"us_stocks": "54", "international_stocks": "46"}},
        )
        assert resp.status_code == 200, resp.text
        server = _performance(admin_client, period="1y", breakdown="asset_class")
        row = next(r for r in server["rows"] if r["key"] == "international_stocks")
        request = _ask(
            admin_client,
            {"kind": "performance_breakdown", "by": "asset_class"},
            {"kind": "performance_breakdown", "by": "asset_class", "row": "international_stocks"},
            {"kind": "performance_breakdown", "by": "asset_class", "row": "cash"},
        )
        table, one, cash = request["anchors"]
        dates = f"{server['period']['start']} to {server['period']['end']}"
        assert table["label"] == f"By asset class · All investment accounts · {dates}"
        assert one["label"] == (
            f"International stocks · By asset class · All investment accounts · {dates}"
        )
        assert cash["label"].startswith("Cash · By asset class · ")
        assert f'"end_value": "{D(row["end_value"]):.2f}"' in request["prompt"]

    @pytest.mark.parametrize(
        ("anchor", "message"),
        [
            ({"by": "account", "row": "not-an-account"}, "not in this breakdown"),
            ({"by": "steps", "row": "bonus"}, "not in this breakdown"),
            ({"by": "asset_class", "row": "bonds"}, "not in this breakdown"),
            ({"by": "holding", "symbol": "QHOLD"}, "a holding has no breakdown"),
            (
                {"by": "asset_class", "symbol": "QHOLD"},
                "a holding has no breakdown by account, holding, tax type or asset class",
            ),
        ],
    )
    def test_bad_breakdowns_are_refused(
        self,
        admin_client: TestClient,
        session: Session,
        anchor: dict[str, Any],
        message: str,
    ) -> None:
        _ledger(session)
        response = _ask(admin_client, {"kind": "performance_breakdown", **anchor}, status=422)
        assert message in response["detail"]

    def test_an_unknown_breakdown_is_malformed(self, admin_client: TestClient) -> None:
        _ask(admin_client, {"kind": "performance_breakdown", "by": "sector"}, status=422)


class TestChart:
    def test_the_performance_chart_with_its_mode(
        self, admin_client: TestClient, session: Session
    ) -> None:
        a, _b = _ledger(session)
        start, end = _ago(365).isoformat(), _ago(0).isoformat()
        request = _ask(
            admin_client,
            {
                "kind": "chart",
                "chart": "investment_performance",
                "account_id": str(a),
                "symbol": "QHOLD",
                "range": {"start": start, "end": end},
                "benchmark": [],
                "mode": "price",
                "series": ["QHOLD price"],
            },
            {"kind": "chart", "chart": "investment_performance", "range": "1y", "mode": "value"},
        )
        holding, whole = request["anchors"]
        assert holding["label"].startswith("Investment performance · QHOLD in assets.a_")
        assert holding["label"].endswith(" · Price")
        assert whole["label"].startswith("Investment performance · All investment accounts · ")
        assert "Start with: investment_performance, list_holdings, read_series" in request["prompt"]
        # The other charts keep their own tools.
        assert "balance_history" not in request["prompt"]

    @pytest.mark.parametrize(
        "anchor",
        [
            {"range": "2w"},
            {"range": "1y", "category": "expenses.food"},
            {"range": "1y", "mode": "candles"},
            {"range": "1y", "group": "retirement", "account_id": "A"},
        ],
    )
    def test_bad_performance_charts_are_refused(
        self, admin_client: TestClient, session: Session, anchor: dict[str, Any]
    ) -> None:
        a, _b = _ledger(session)
        if anchor.get("account_id") == "A":
            anchor = {**anchor, "account_id": str(a)}
        _ask(
            admin_client, {"kind": "chart", "chart": "investment_performance", **anchor}, status=422
        )


def test_starting_questions_are_served(admin_client: TestClient) -> None:
    response = admin_client.get(f"{QUEUE}/questions")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["figure"]["question"][0] == "How is this figure worked out?"
    assert body["performance_breakdown"]["change"] == []
    # An agent's read token may read them too.
    reader, _ = token(admin_client, "read")
    assert admin_client.get(f"{QUEUE}/questions", headers=reader).json() == body
