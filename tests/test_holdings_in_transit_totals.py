"""A sale's cash in transit counts exactly once, whether or not the shares
left behind have a price (decision 104; #1385, #1389).

- #1385: today's live cash balance already holds the sale's future-dated
  cash posting, so today's Holdings total, the account's value and the
  asset mix leave the line's ``in_transit`` out of the cash.
- #1389: a line whose remaining shares have no close keeps its cash in
  transit in net worth, Performance, the account's chart, Holdings and the
  mix: the shares add nothing, the cash adds itself.

Synthetic symbols and amounts; Decimal (as strings) throughout.
"""

import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from purser import db, ledger, networth
from purser.holdings import summary
from purser.holdings.portfolio import portfolio
from purser.investments import allocation
from purser.investments import performance as perf
from purser.models import Account
from tests.conftest import today
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_mcp import live_server as live_server
from tests.test_performance_flows import _close, _event, _flat, _position, _transfer

D = Decimal


def _ago(days: int) -> date:
    return today() - timedelta(days=days)


@pytest.fixture
def session(admin_client: TestClient) -> Iterator[Session]:
    with db.get_sessionmaker()() as s:
        yield s


def _accounts(session: Session) -> tuple[Account, Account]:
    checking = ledger.create_account(
        session,
        name="Checking",
        type_="checking",
        path=f"assets.checking_{uuid.uuid4().hex[:6]}",
        actor_token_id=None,
    )
    _flat(session, checking, "income.salary", "100000", _ago(60))
    broker = ledger.create_account(
        session,
        name="Taxable",
        type_="brokerage",
        path=f"assets.taxable_{uuid.uuid4().hex[:6]}",
        investment_group="brokerage",
        tax_treatment="taxable",
        holdings_source="manual",
        actor_token_id=None,
    )
    session.flush()
    return checking, broker


def _value(session: Session, account: Account, day: date) -> Decimal:
    entry = {b["account_id"]: b for b in networth.net_worth_at(session, day)["breakdown"]}
    return D(entry[account.id]["value"])


def _classes(answer: allocation.AssetMix) -> dict[str, Decimal]:
    return {c.asset_class: c.value for c in answer.classes}


class TestTodaysTotalCountsTheCashOnce:
    """#1385: 1000 of cash and 6 VTI at 100; 5 sold today at 100, the cash
    landing in two days."""

    def _world(self, session: Session) -> Account:
        checking, broker = _accounts(session)
        _transfer(session, checking, broker, "1000", _ago(30))
        _close(session, "VTI", "100", _ago(30))
        position = _position(session, broker, "VTI", "6", _ago(29))
        allocation.set_mix(session, symbol="VTI", mix={"us_stocks": D(100)}, token=None)
        _event(
            session,
            position,
            "sell",
            "5",
            today(),
            price=D(100),
            settle_on=today() + timedelta(days=2),
        )
        session.commit()
        return broker

    def test_the_holdings_total_is_the_cash_and_the_line(self, session: Session) -> None:
        broker = self._world(session)
        found = summary.summarize(session, broker)
        (line,) = found.lines
        assert (line.symbol, line.market_value, line.in_transit) == (
            "VTI",
            D("600.0000"),
            D("500.0000"),
        )
        assert found.cash == D(1000)
        assert found.total == D(1600)
        # The day before the sale reads the same total.
        assert summary.summarize(session, broker, as_of=_ago(1)).total == D(1600)

    def test_the_accounts_value_agrees(self, session: Session, admin_client: TestClient) -> None:
        broker = self._world(session)
        reported = networth.reported_balances(session, [broker.id])[broker.id]
        assert reported.balance == D(1600)
        assert _value(session, broker, today()) == D(1600)  # net worth, already right
        listed = admin_client.get(f"/accounts/{broker.id}").json()
        assert D(listed["balance"]) == D(1600)

    def test_the_mix_counts_the_sales_cash_once(
        self, session: Session, admin_client: TestClient
    ) -> None:
        broker = self._world(session)
        answer = allocation.mix(session, account_id=broker.id)
        assert answer.total == D(1600)
        assert _classes(answer) == {"us_stocks": D(100), "cash": D(1500)}
        body = admin_client.get("/investments/allocation", params={"account": str(broker.id)})
        assert D(body.json()["total"]) == D(1600)


class TestUnpricedSharesKeepTheirCashInTransit:
    """#1389: 5000 in; 30 of a symbol with no close bought at 100 from the
    cash; 5 sold at 100, the cash landing later. The shares count as
    nothing; the sale's 500 counts from the trade date on."""

    def _world(self, session: Session, *, sold: date, settles: date) -> Account:
        checking, broker = _accounts(session)
        _transfer(session, checking, broker, "5000", _ago(30))
        position = _position(session, broker, "QNOPRICE", "0", _ago(29))
        _event(session, position, "buy", "30", _ago(20), price=D(100), funded_from="cash")
        _event(session, position, "sell", "5", sold, price=D(100), settle_on=settles)
        session.commit()
        return broker

    def test_net_worth_performance_and_the_accounts_chart(self, session: Session) -> None:
        # Sold five days ago, landed two days ago: no jump on the landing day.
        broker = self._world(session, sold=_ago(5), settles=_ago(2))
        days = [_ago(n) for n in range(7, -1, -1)]
        expected = {day: D(2000) if day < _ago(5) else D(2500) for day in days}
        assert {day: _value(session, broker, day) for day in days} == expected
        chart = perf.compute(session, account_id=broker.id, period="1m", chart=True, benchmarks=[])
        charted = {p.on: D(p.value) for p in chart.points if p.on in expected}
        assert charted == expected
        series, _method = networth.account_balance_series(session, broker, dates=days)
        assert series == expected

    def test_todays_holdings_and_mix(
        self, session: Session, admin_client: TestClient, live_server: LiveServer
    ) -> None:
        broker = self._world(session, sold=_ago(2), settles=today() + timedelta(days=1))
        assert _value(session, broker, today()) == D(2500)
        found = summary.summarize(session, broker)
        (line,) = found.lines
        assert line.market_value is None and line.no_price
        assert line.in_transit == D("500.0000")
        assert (found.cash, found.total) == (D(2000), D(2500))
        assert (found.cash_weight_pct, line.weight_pct) == (D("80.00"), D("20.00"))
        assert networth.reported_balances(session, [broker.id])[broker.id].balance == D(2500)
        answer = allocation.mix(session, account_id=broker.id)
        assert (answer.total, _classes(answer)) == (D(2500), {"cash": D(2500)})
        history = allocation.history(session, account_id=broker.id, period="1m")
        assert history.points[-1].total == D(2500)
        by_holding = portfolio(session, account_id=broker.id, group_by="holding")
        (held,) = by_holding.sections[0].holdings
        (account,) = by_holding.accounts
        assert (held.market_value, held.weight_pct, held.price) == (D(500), D("20.00"), None)
        assert held.market_value + account.summary.cash == by_holding.sections[0].total
        by_class = portfolio(session, account_id=broker.id, group_by="asset_class")
        sections = {s.key: s.total for s in by_class.sections}
        assert sections["cash"] == D(2500)
        assert sum((t or D(0) for t in sections.values()), D(0)) == D(2500)
        token = admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()
        (answer,) = _mcp_call(
            live_server.url, token["token"], [("list_holdings", {"account": str(broker.id)})]
        )
        assert D(answer["accounts"][0]["market_value"]) == D(500)


class TestAnUnsettledBuyOwesItsCost:
    """A buy from the account's cash that settles in two days carries its
    cost as negative cash in transit: 5000 in, 10 bought at 100 today. With
    a close the shares are worth what is owed (5000); with none they count
    as nothing and the 1000 owed still does (4000)."""

    @pytest.mark.parametrize(("priced", "total"), [(True, D(5000)), (False, D(4000))])
    def test_every_total_agrees(self, session: Session, priced: bool, total: Decimal) -> None:
        checking, broker = _accounts(session)
        _transfer(session, checking, broker, "5000", _ago(30))
        if priced:
            _close(session, "QBUY", "100", _ago(30))
        position = _position(session, broker, "QBUY", "0", _ago(29))
        _event(
            session,
            position,
            "buy",
            "10",
            today(),
            price=D(100),
            funded_from="cash",
            settle_on=today() + timedelta(days=2),
        )
        session.commit()
        found = summary.summarize(session, broker)
        (line,) = found.lines
        assert line.in_transit == D("-1000.0000")
        assert (found.cash, found.total) == (D(5000), total)
        assert networth.reported_balances(session, [broker.id])[broker.id].balance == total
        assert _value(session, broker, today()) == total
        assert allocation.mix(session, account_id=broker.id).total == total
