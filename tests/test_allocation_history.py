"""The mix over time (#1345, decision 349): ``allocation.history``,
``GET /investments/allocation/history``, ``purser://asset-mix/...`` and
``asset_mix``'s ``series_uri``.

Three synthetic accounts at constant closes:

- Taxable (hand-tracked, brokerage, taxable): 5000 in 200 days ago, 30 VTI
  bought at 100 from its cash 150 days ago (VTI: all US stocks).
- Plan (feed, retirement, tax-deferred): cash 1000 since 300 days ago, but
  its first holdings set is 60 days ago, so it joins then (decision 342):
  TDF (a 54/36/9/1 blend), ``btc-usd`` (fed lowercase, typed crypto as
  BTC-USD) and QZERO, 10 shares the feed values at 0 (valued from its close
  of 20, decision 92; unclassified).
- Gone (feed, brokerage, taxable): 50000 in, 50000 of VTI bought, and closed
  40 days ago while still holding it.

Synthetic symbols and amounts; Decimal (as strings) throughout.
"""

import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session

from purser import db, ledger
from purser.holdings import service as service_holdings
from purser.investments import allocation
from purser.investments import performance as service
from purser.models import Account, HoldingsSnapshot, SecuritySetting
from tests.conftest import today
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_performance_flows import _close, _event, _flat, _position, _transfer

D = Decimal
CLOSED_AGO = 40
PLAN_STARTS_AGO = 60


def _ago(days: int) -> date:
    return today() - timedelta(days=days)


def _brokerage(
    session: Session, name: str, *, group: str, tax: str, manual: bool = False
) -> Account:
    account = ledger.create_account(
        session,
        name=name,
        type_="brokerage",
        path=f"assets.{name.lower()}_{uuid.uuid4().hex[:6]}",
        investment_group=group,
        tax_treatment=tax,
        holdings_source="manual" if manual else None,
        actor_token_id=None,
    )
    session.flush()
    return account


def _feed(
    session: Session, account: Account, on: date, symbol: str, value: str, quantity: str = "1"
) -> None:
    session.add(
        HoldingsSnapshot(
            account_id=account.id,
            as_of=on,
            symbol=symbol,
            quantity=D(quantity),
            market_value=D(value),
            source="feed",
        )
    )
    session.flush()


def _mix(session: Session, symbol: str, **weights: str) -> None:
    allocation.set_mix(
        session, symbol=symbol, mix={c: D(w) for c, w in weights.items()}, token=None
    )


@dataclass
class World:
    taxable: uuid.UUID
    plan: uuid.UUID
    gone: uuid.UUID


def _unpriced_sale(session: Session, checking: Account) -> None:
    """A hand-tracked account holding a symbol with no close: 5000 in, 30
    bought at 100, 5 sold two days ago with the cash landing tomorrow. The
    line has no value; its cash in transit counts all the same (#1389)."""
    account = _brokerage(session, "Unpriced", group="brokerage", tax="taxable", manual=True)
    _transfer(session, checking, account, "5000", _ago(30))
    position = _position(session, account, "QNOPRICE", "0", _ago(29))
    _event(session, position, "buy", "30", _ago(20), price=D(100), funded_from="cash")
    _event(
        session,
        position,
        "sell",
        "5",
        _ago(2),
        price=D(100),
        settle_on=today() + timedelta(days=1),
    )


def _world(session: Session, *, unpriced: bool = False) -> World:
    checking = ledger.create_account(
        session,
        name="Checking",
        type_="checking",
        path=f"assets.checking_{uuid.uuid4().hex[:6]}",
        actor_token_id=None,
    )
    _flat(session, checking, "income.salary", "100000", _ago(400))
    _close(session, "VTI", "100", _ago(400))
    _close(session, "QZERO", "20", _ago(400))

    taxable = _brokerage(session, "Taxable", group="brokerage", tax="taxable", manual=True)
    _transfer(session, checking, taxable, "5000", _ago(200))
    position = _position(session, taxable, "VTI", "0", _ago(199))
    _event(session, position, "buy", "30", _ago(150), price=D(100), funded_from="cash")

    plan = _brokerage(session, "Plan", group="retirement", tax="tax_deferred")
    _transfer(session, checking, plan, "1000", _ago(300))
    for on, tdf, btc in ((_ago(PLAN_STARTS_AGO), "1000", "200"), (_ago(10), "1200", "250")):
        _feed(session, plan, on, "TDF", tdf)
        _feed(session, plan, on, "btc-usd", btc)
        _feed(session, plan, on, "QZERO", "0", quantity="10")

    gone = _brokerage(session, "Gone", group="brokerage", tax="taxable")
    _transfer(session, checking, gone, "50000", _ago(120))
    _flat(session, gone, "expenses.investments", "-50000", _ago(119))
    # 500 shares at VTI's close of 100.
    _feed(session, gone, _ago(119), "VTI", "50000", quantity="500")
    _feed(session, gone, _ago(80), "VTI", "50000", quantity="500")

    if unpriced:
        _unpriced_sale(session, checking)

    session.add(SecuritySetting(symbol="BTC-USD", kind="crypto"))
    session.flush()
    _mix(session, "VTI", us_stocks="100")
    _mix(session, "TDF", us_stocks="54", international_stocks="36", bonds="9", cash="1")
    session.commit()
    ledger.close_account(
        session,
        account_id=gone.id,
        adjustment_category=None,
        token=None,
        closed_on=_ago(CLOSED_AGO),
    )
    session.commit()
    return World(taxable.id, plan.id, gone.id)


@pytest.fixture
def session(admin_client: TestClient) -> Iterator[Session]:
    with db.get_sessionmaker()() as s:
        yield s


def _values(point: allocation.MixPoint) -> dict[str, Decimal]:
    return {c.asset_class: c.value for c in point.classes}


def _daily(session: Session, start: date, **scope: object) -> dict[date, allocation.MixPoint]:
    found = allocation.history(session, start=start, daily=True, **scope)  # type: ignore[arg-type]
    return {p.on: p for p in found.points}


class TestHistory:
    @pytest.mark.parametrize("period", ["1m", "3m", "1y", "all"])
    def test_each_sample_day_sums_to_the_performance_chart(
        self, session: Session, period: str
    ) -> None:
        # With a line that has no value whose sale's cash is in transit: that
        # cash is in both totals (#1389).
        _world(session, unpriced=True)
        found = allocation.history(session, period=period)
        chart = service.compute(session, period=period, benchmarks=[], chart=True)
        assert [p.on for p in found.points] == [p.on for p in chart.points]
        assert len(found.points) <= 401
        for mine, theirs in zip(found.points, chart.points, strict=True):
            assert sum(_values(mine).values(), D(0)) == mine.total == theirs.value, mine.on
        assert found.start == chart.start and found.end == chart.end
        assert found.clamped_from == chart.clamped_from

    @pytest.mark.parametrize(
        "scope", [{"group": "retirement"}, {"tax_treatment": "taxable"}, {"account": "gone"}]
    )
    def test_a_scope_sums_to_its_performance_chart(
        self, session: Session, scope: dict[str, str]
    ) -> None:
        world = _world(session)
        args: dict[str, object] = dict(scope)
        if "account" in args:
            args = {"account_id": getattr(world, str(args.pop("account")))}
        found = allocation.history(session, period="1y", **args)  # type: ignore[arg-type]
        chart = service.compute(session, period="1y", benchmarks=[], chart=True, **args)  # type: ignore[arg-type]
        assert [(p.on, p.total) for p in found.points] == [(p.on, p.value) for p in chart.points]

    def test_a_closed_account_adds_nothing_after_its_close_date(self, session: Session) -> None:
        world = _world(session)
        days = _daily(session, _ago(100))
        before = _values(days[_ago(CLOSED_AGO + 1)])
        # The day before its close date, Gone's VTI is counted, and its cash is 0.
        assert before["us_stocks"] == D(3000) + D(50000) + D(540)
        for day in (_ago(CLOSED_AGO), _ago(CLOSED_AGO - 1), today()):
            values = _values(days[day])
            # From its close date on, nothing from it: no +US stocks, no -cash.
            assert values["us_stocks"] == D(3000) + D("0.54") * (1000 if day < _ago(10) else 1200)
            assert values["cash"] > 0
        # Its own history ends the day before its close date.
        own = allocation.history(session, account_id=world.gone, period="1y")
        assert own.end == _ago(CLOSED_AGO + 1)
        assert _values(own.points[-1]) == {"us_stocks": D(50000)}

    def test_an_account_that_joins_partway_adds_nothing_before_its_start(
        self, session: Session
    ) -> None:
        world = _world(session)
        days = _daily(session, _ago(100))
        # Plan has had 1000 of cash since 300 days ago, but no value before its
        # first holdings set: Taxable's 2000 is the only cash.
        assert _values(days[_ago(PLAN_STARTS_AGO + 1)])["cash"] == D(2000)
        joined = _values(days[_ago(PLAN_STARTS_AGO)])
        assert joined["cash"] == D(2000) + D(1000) + D(10)  # TDF's 1%
        own = allocation.history(session, account_id=world.plan, period="1y")
        assert own.points[0].on == _ago(PLAN_STARTS_AGO)
        assert own.clamped_from == _ago(364)

    def test_the_blend_crypto_and_a_zero_valued_feed_row(self, session: Session) -> None:
        world = _world(session)
        found = allocation.history(session, account_id=world.plan, period="1m")
        last = found.points[-1]
        assert _values(last) == {
            "us_stocks": D(648),
            "international_stocks": D(432),
            "bonds": D(108),
            "cash": D(1012),  # 1000 of cash and TDF's 1%
            "crypto": D(250),  # btc-usd, typed crypto as BTC-USD
            "unclassified": D(200),  # QZERO: 10 at the stored close of 20
        }
        assert last.total == D(2650)
        shares = {c.asset_class: (c.share, c.bar_share) for c in last.classes}
        assert shares["us_stocks"] == (D("24.5"), D("24.5"))
        assert found.end_shares == {c.asset_class: c.share for c in last.classes}

    def test_cash_in_transit_is_cash(self, session: Session) -> None:
        """A sale's cash that has not landed sits inside its row's value
        (decision 104) but counts as cash, as ``allocation.mix`` counts it."""
        world = _world(session)
        position = service_holdings.open_position(session, world.taxable, "VTI")
        assert position is not None
        service_holdings.record_event(
            session,
            position_id=position.id,
            kind="sell",
            occurred_on=_ago(2),
            quantity=D(5),
            price=D(100),
            token=None,
            settle_on=today() + timedelta(days=1),
        )
        session.commit()
        found = allocation.history(session, account_id=world.taxable, end=_ago(1), period="1m")
        last = _values(found.points[-1])
        assert last == {"us_stocks": D(2500), "cash": D(2500)}  # 2000 and the sale's 500
        on_day = allocation.mix(session, account_id=world.taxable, as_of=_ago(1))
        assert {c.asset_class: c.value for c in on_day.classes} == last

    def test_negative_cash_is_off_the_bar(self, session: Session) -> None:
        margin = _brokerage(session, "Margin", group="brokerage", tax="taxable")
        _feed(session, margin, _ago(20), "VTI", "1000")
        _flat(session, margin, "expenses.fees", "-200", _ago(15))
        _mix(session, "VTI", us_stocks="100")
        session.commit()
        last = allocation.history(session, period="1m").points[-1]
        classes = {c.asset_class: c for c in last.classes}
        assert last.total == D(800)
        assert (classes["cash"].value, classes["cash"].share) == (D(-200), D("-25.0"))
        assert classes["cash"].bar_share is None
        assert classes["us_stocks"].bar_share == D("100.0")
        assert classes["us_stocks"].share == D("125.0")

    def test_values_are_rounded_to_add_up_to_the_day(self, session: Session) -> None:
        plan = _brokerage(session, "Plan", group="retirement", tax="tax_deferred")
        _feed(session, plan, _ago(5), "QTHIRD", "100.0001")
        _mix(
            session,
            "QTHIRD",
            us_stocks="33.3333",
            international_stocks="33.3333",
            bonds="33.3334",
        )
        session.commit()
        last = allocation.history(session, period="1m").points[-1]
        assert last.total == D("100.0001")
        # To the ten-thousandth, as the Performance chart values the day.
        chart = service.compute(session, period="1m", benchmarks=[], chart=True)
        assert chart.points[-1].value == last.total
        assert sum(_values(last).values(), D(0)) == D("100.0001")
        assert all(v == v.quantize(D("0.0001")) for v in _values(last).values())

    def test_nothing_held_is_an_empty_history(self, session: Session) -> None:
        found = allocation.history(session, period="1y")
        assert all(p.total == 0 and p.classes == [] for p in found.points)
        assert found.end_shares == {}

    def test_the_statements_do_not_grow_with_the_period(self, session: Session) -> None:
        _world(session)
        engine = session.get_bind()
        counts = []
        seen = [0]

        def count(*_args: object) -> None:
            seen[0] += 1

        for period, daily in (("1m", False), ("all", False), ("1m", True), ("all", True)):
            seen[0] = 0
            event.listen(engine, "before_cursor_execute", count)
            try:
                allocation.history(session, period=period, daily=daily)
            finally:
                event.remove(engine, "before_cursor_execute", count)
            counts.append(seen[0])
        assert len(set(counts)) == 1, counts

    def test_an_end_after_today_is_refused(self, session: Session) -> None:
        from purser.ledger import LedgerError

        with pytest.raises(LedgerError):
            allocation.history(session, end=today() + timedelta(days=1))


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


def test_rest_answers_the_history(admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as s:
        world = _world(s)
    body = admin_client.get("/investments/allocation/history", params={"period": "1m"}).json()
    assert body["period"]["end"] == today().isoformat()
    assert body["period"]["opening_date"] == _ago(30).isoformat()
    assert body["clamped_from"] is None
    last = body["points"][-1]
    assert last["date"] == today().isoformat()
    assert last["total"] == "7650.0000"
    assert last["classes"]["us_stocks"] == {
        "value": "3648.0000",
        "share": "47.7",
        "bar_share": "47.7",
    }
    assert list(last["classes"]) == [
        "us_stocks",
        "international_stocks",
        "bonds",
        "cash",
        "crypto",
        "unclassified",
    ]
    assert body["end_shares"] == {k: v["share"] for k, v in last["classes"].items()}
    scoped = admin_client.get(
        "/investments/allocation/history",
        params={"account": str(world.plan), "start": _ago(9).isoformat()},
    ).json()
    assert scoped["points"][0]["date"] == _ago(10).isoformat()  # the opening day
    assert scoped["points"][-1]["total"] == "2650.0000"


def test_rest_refuses_a_future_end_and_an_unknown_account(admin_client: TestClient) -> None:
    resp = admin_client.get(
        "/investments/allocation/history",
        params={"end": (today() + timedelta(days=1)).isoformat()},
    )
    assert resp.status_code == 422
    resp = admin_client.get(
        "/investments/allocation/history", params={"account": str(uuid.uuid4())}
    )
    assert resp.status_code == 404


def test_rest_needs_only_read_scope(admin_client: TestClient) -> None:
    token = admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()[
        "token"
    ]
    resp = admin_client.get(
        "/investments/allocation/history", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# MCP: asset_mix's series_uri and the daily resource
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


def _reader(admin_client: TestClient) -> str:
    return str(
        admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()["token"]
    )


def test_the_series_uri_reads_every_day(live_server: LiveServer, admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as s:
        world = _world(s)
    token = _reader(admin_client)
    (answer, scoped, then) = _mcp_call(
        live_server.url,
        token,
        [
            ("asset_mix", {}),
            ("asset_mix", {"account": str(world.plan)}),
            ("asset_mix", {"tax_treatment": "taxable", "as_of": _ago(50).isoformat()}),
        ],
    )
    assert answer["series_uri"] == "purser://asset-mix/all/1y"
    assert scoped["series_uri"] == f"purser://asset-mix/account:{world.plan}/1y"
    first = (date.fromisoformat(then["as_of"]) - timedelta(days=364)).isoformat()
    assert then["series_uri"] == f"purser://asset-mix/tax:taxable/{first}_{_ago(50).isoformat()}"
    (series,) = _mcp_call(live_server.url, token, [("read_series", {"uri": answer["series_uri"]})])
    assert "today's mixes" in series["mixes"]
    days = series["days"]
    # Every day from Taxable's first value 200 days ago (the year clamped).
    assert len(days) == 201
    assert days[0]["date"] == series["opening_date"] == _ago(200).isoformat()
    assert series["clamped_from"] == _ago(364).isoformat()
    assert days[-1]["date"] == today().isoformat()
    assert D(days[-1]["total"]) == D(answer["total"])
    assert D(days[-1]["classes"]["crypto"]["value"]) == D(250)
    for day in days:
        assert sum((D(c["value"]) for c in day["classes"].values()), D(0)) == D(day["total"])
        assert all(D(c["value"]) for c in day["classes"].values())  # no zero classes
    (account_series,) = _mcp_call(
        live_server.url, token, [("read_series", {"uri": scoped["series_uri"]})]
    )
    assert account_series["days"][0]["date"] == _ago(PLAN_STARTS_AGO).isoformat()
    (whole,) = _mcp_call(
        live_server.url, token, [("read_series", {"uri": "purser://asset-mix/all/all"})]
    )
    # All is every day since the first value, within the ten-year cap,
    # and no clamp of what was asked.
    assert whole["days"][0]["date"] == _ago(200).isoformat()
    assert whole["clamped_from"] is None
    (window,) = _mcp_call(live_server.url, token, [("read_series", {"uri": then["series_uri"]})])
    assert window["days"][-1]["date"] == _ago(50).isoformat()
    assert len(json.dumps(answer)) <= _bound()


def test_the_resource_refuses_a_holding_scope(
    live_server: LiveServer, admin_client: TestClient
) -> None:
    (answer,) = _mcp_call(
        live_server.url,
        _reader(admin_client),
        [("read_series", {"uri": "purser://asset-mix/holding:all:VTI/1y"})],
    )
    assert "error" in answer


def _bound() -> int:
    from purser.mcp.tools_holdings import ASSET_MIX_MAX_CHARS

    return ASSET_MIX_MAX_CHARS
