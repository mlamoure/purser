"""The asset mix read (#1345, decision 349): ``allocation.mix`` for a scope
and day, ``GET /investments/allocation`` and the MCP tool ``asset_mix``.

Three synthetic accounts, one per tax type and account group:

- Taxable (hand-tracked, brokerage): VTI 1000 (set: all US stocks), QUNC 100
  (unclassified), cash +500. Total 1600.
- Deferred (feed, retirement): TDF 1000 (a 54/36/9/1 blend), a plan fund
  named by a description 300 (unclassified), ``btc-usd`` 200 (fed lowercase,
  typed crypto as BTC-USD), QUNC 50, cash -50. Total 1500.
- Free (feed, other): TDF 500, ``eth-usd`` 50 (typed crypto, with a stored
  mix of all other, which wins), QUNC 30, no cash. Total 580.

Synthetic symbols and amounts; Decimal (as strings) throughout.
"""

import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from purser import db, ledger
from purser.holdings import service
from purser.holdings.portfolio import portfolio
from purser.investments import allocation
from purser.ledger import LedgerError, NotFoundError
from purser.models import Account, HoldingsSnapshot, SecurityMix, SecuritySetting
from tests.conftest import today
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_performance_flows import _close, _flat, _position

D = Decimal
PLAN_FUND = "Stable Value Trust Fund II"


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


def _feed(session: Session, account: Account, on: date, symbol: str, value: str) -> None:
    session.add(
        HoldingsSnapshot(
            account_id=account.id,
            as_of=on,
            symbol=symbol,
            quantity=D(1),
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
    deferred: uuid.UUID
    free: uuid.UUID


def _world(session: Session) -> World:
    taxable = _brokerage(session, "Taxable", group="brokerage", tax="taxable", manual=True)
    _close(session, "VTI", "100", _ago(3))
    _close(session, "QUNC", "20", _ago(3))
    _position(session, taxable, "VTI", "10", _ago(10))
    _position(session, taxable, "QUNC", "5", _ago(10))
    _flat(session, taxable, "income.interest", "500", _ago(9))

    deferred = _brokerage(session, "Deferred", group="retirement", tax="tax_deferred")
    for symbol, value in (("TDF", "1000"), (PLAN_FUND, "300"), ("btc-usd", "200"), ("QUNC", "50")):
        _feed(session, deferred, _ago(2), symbol, value)
    _flat(session, deferred, "expenses.fees", "-50", _ago(5))

    free = _brokerage(session, "Free", group="other", tax="tax_free")
    for symbol, value in (("TDF", "500"), ("eth-usd", "50"), ("QUNC", "30")):
        _feed(session, free, _ago(2), symbol, value)

    session.add(SecuritySetting(symbol="BTC-USD", kind="crypto"))
    session.add(SecuritySetting(symbol="ETH-USD", kind="crypto"))
    session.flush()
    _mix(session, "VTI", us_stocks="100")
    _mix(session, "TDF", us_stocks="54", international_stocks="36", bonds="9", cash="1")
    _mix(session, "eth-usd", other="100")
    session.commit()
    return World(taxable.id, deferred.id, free.id)


@pytest.fixture
def session(admin_client: TestClient) -> Iterator[Session]:
    with db.get_sessionmaker()() as s:
        yield s


def _classes(answer: allocation.AssetMix) -> dict[str, allocation.MixClass]:
    return {c.asset_class: c for c in answer.classes}


class TestMix:
    def test_every_class_its_parts_and_their_sources(self, session: Session) -> None:
        world = _world(session)
        answer = allocation.mix(session)
        assert answer.total == D(3680)
        assert [c.asset_class for c in answer.classes] == [
            "us_stocks",
            "international_stocks",
            "bonds",
            "cash",
            "crypto",
            "other",
            "unclassified",
        ]
        classes = _classes(answer)
        assert {k: c.value for k, c in classes.items()} == {
            "us_stocks": D(1810),
            "international_stocks": D(540),
            "bonds": D(135),
            "cash": D(465),
            "crypto": D(200),
            "other": D(50),
            "unclassified": D(480),
        }
        assert sum((c.value for c in answer.classes), D(0)) == answer.total
        assert classes["us_stocks"].share == D("49.2")  # 1810 / 3680

        us = classes["us_stocks"]
        assert [(p.symbol, p.value, p.weight, p.source) for p in us.parts] == [
            ("VTI", D(1000), D(100), "set"),
            ("TDF", D(810), D(54), "set"),
        ]
        assert us.holdings == 2
        vti, tdf = us.parts
        assert vti.account_id == world.taxable and vti.origin == "manual"
        assert tdf.account_id is None  # two holders
        assert vti.share == D("27.2")  # 1000 / 3680

        cash = classes["cash"]
        assert [(p.symbol, p.value, p.weight, p.source) for p in cash.parts] == [
            (None, D(450), D(100), "cash"),  # +500 and -50: account cash is one part
            ("TDF", D(15), D(1), "set"),
        ]
        assert cash.parts[0].account_id is None

        [btc] = classes["crypto"].parts
        assert (btc.symbol, btc.source, btc.weight) == ("btc-usd", "crypto", D(100))
        [eth] = classes["other"].parts  # a stored mix wins over the crypto type
        assert (eth.symbol, eth.source) == ("eth-usd", "set")

        unclassified = classes["unclassified"]
        assert [(p.symbol, p.value, p.source) for p in unclassified.parts] == [
            (PLAN_FUND, D(300), None),
            ("QUNC", D(180), None),
        ]
        assert answer.unclassified.value == D(480)
        assert answer.unclassified.share == D("13.0")
        assert [(s.symbol, s.value) for s in answer.unclassified.symbols] == [
            (PLAN_FUND, D(300)),
            ("QUNC", D(180)),
        ]
        # Every class is positive: the bar is the shares of the total.
        assert all(c.bar_share == c.share for c in answer.classes)

    def test_a_negative_cash_class_is_off_the_bar(self, session: Session) -> None:
        world = _world(session)
        answer = allocation.mix(session, account_id=world.deferred)
        classes = _classes(answer)
        assert answer.total == D(1500)
        assert classes["cash"].value == D(-40)  # the blend's 1% (10) and -50 cash
        assert classes["cash"].share == D("-2.7")
        assert classes["cash"].bar_share is None
        # The positive classes' sum is 1540.
        assert classes["us_stocks"].bar_share == D("35.1")  # 540 / 1540
        assert classes["unclassified"].bar_share == D("22.7")  # 350 / 1540
        tdf, cash = classes["cash"].parts  # largest first
        assert (tdf.symbol, tdf.value) == ("TDF", D(10))
        assert (cash.symbol, cash.value, cash.account_id) == (None, D(-50), world.deferred)

    def test_the_grid_by_tax_type_and_by_account_group(self, session: Session) -> None:
        _world(session)
        answer = allocation.mix(session)
        by_tax = {r.asset_class: r for r in answer.location.tax_treatment}
        assert [(c.key, c.value) for c in by_tax["us_stocks"].cells] == [
            ("taxable", D(1000)),
            ("tax_deferred", D(540)),
            ("tax_free", D(270)),
        ]
        assert [c.share_of_class for c in by_tax["us_stocks"].cells] == [
            D("55.2"),
            D("29.8"),
            D("14.9"),
        ]
        assert [(c.key, c.value) for c in by_tax["crypto"].cells] == [
            ("taxable", D(0)),
            ("tax_deferred", D(200)),
            ("tax_free", D(0)),
        ]
        assert [(t.key, t.value) for t in answer.location.totals["tax_treatment"]] == [
            ("taxable", D(1600)),
            ("tax_deferred", D(1500)),
            ("tax_free", D(580)),
        ]
        by_group = {r.asset_class: r for r in answer.location.group}
        assert [(c.key, c.value) for c in by_group["unclassified"].cells] == [
            ("brokerage", D(100)),
            ("retirement", D(350)),
            ("other", D(30)),
        ]
        assert [(t.key, t.value) for t in answer.location.totals["group"]] == [
            ("brokerage", D(1600)),
            ("retirement", D(1500)),
            ("other", D(580)),
        ]

    @pytest.mark.parametrize(
        "scope",
        [
            {},
            {"group": "retirement"},
            {"group": "brokerage"},
            {"tax_treatment": "tax_free"},
            {"tax_treatment": "tax_deferred"},
            {"account": "taxable"},
        ],
    )
    def test_each_scope_totals_what_the_holdings_tab_totals(
        self, session: Session, scope: dict[str, str]
    ) -> None:
        world = _world(session)
        args: dict[str, Any] = dict(scope)
        if "account" in args:
            args = {"account_id": getattr(world, args.pop("account"))}
        answer = allocation.mix(session, **args)
        held = portfolio(session, **args)
        assert answer.total == sum((a.summary.total for a in held.accounts), D(0))
        assert sum((c.value for c in answer.classes), D(0)) == answer.total

    def test_as_of_reads_the_set_in_effect_that_day(self, session: Session) -> None:
        plan = _brokerage(session, "Plan", group="retirement", tax="tax_deferred")
        _feed(session, plan, _ago(40), "TDF", "800")
        _feed(session, plan, _ago(2), "TDF", "1200")
        _mix(session, "TDF", us_stocks="54", international_stocks="36", bonds="9", cash="1")
        session.commit()
        then = allocation.mix(session, as_of=_ago(20))
        assert then.as_of == _ago(20)
        assert _classes(then)["us_stocks"].value == D("432")  # 54% of 800
        assert _classes(allocation.mix(session))["us_stocks"].value == D("648")

    def test_cash_in_transit_is_cash(self, session: Session) -> None:
        """A sale's cash that has not landed sits inside the line's value
        (decision 104) but counts as cash in the mix; a line holding no
        shares, only that cash, is all cash and never unclassified. Read the
        day before today: the live balance already holds the cash dated
        after it."""
        world = _world(session)
        settle = today() + timedelta(days=1)
        for symbol, quantity, price in (("VTI", "5", "100"), ("QUNC", "5", "20")):
            position = service.open_position(session, world.taxable, symbol)
            assert position is not None
            service.record_event(
                session,
                position_id=position.id,
                kind="sell",
                occurred_on=_ago(2),
                quantity=D(quantity),
                price=D(price),
                token=None,
                settle_on=settle,
            )
        session.commit()
        answer = allocation.mix(session, account_id=world.taxable, as_of=_ago(1))
        classes = _classes(answer)
        assert answer.total == D(1600)
        assert [(p.symbol, p.value) for p in classes["us_stocks"].parts] == [("VTI", D(500))]
        [cash] = classes["cash"].parts
        assert (cash.symbol, cash.value, cash.source) == (None, D(1100), "cash")  # 500 + 500 + 100
        assert "unclassified" not in classes
        assert answer.unclassified.symbols == []

    def test_an_account_and_a_group_together_are_refused(self, session: Session) -> None:
        world = _world(session)
        with pytest.raises(LedgerError, match="its own scope"):
            allocation.mix(session, account_id=world.taxable, group="brokerage")

    def test_a_scope_must_be_an_investment_account(self, session: Session) -> None:
        checking = ledger.create_account(
            session,
            name="Checking",
            type_="checking",
            path="assets.checking_x",
            actor_token_id=None,
        )
        session.commit()
        with pytest.raises(LedgerError, match="not an investment account"):
            allocation.mix(session, account_id=checking.id)
        with pytest.raises(NotFoundError):
            allocation.mix(session, account_id=uuid.uuid4())

    def test_in_cents_every_set_adds_up(self, session: Session) -> None:
        """A 100.01 line split 50/50: rounded on their own, the classes would
        be 50.01 and 50.01 against a total of 100.01."""
        plan = _brokerage(session, "Plan", group="retirement", tax="tax_deferred")
        _feed(session, plan, _ago(1), "HALF", "100.01")
        _mix(session, "HALF", us_stocks="50", bonds="50")
        session.commit()
        answer = allocation.mix(session, quantum=allocation.CENT)
        assert answer.total == D("100.01")
        assert sorted(c.value for c in answer.classes) == [D("50.00"), D("50.01")]

    def test_no_holdings_is_an_empty_mix(self, session: Session) -> None:
        answer = allocation.mix(session)
        assert answer.total == 0 and answer.classes == []
        assert answer.unclassified.value == 0 and answer.unclassified.share is None
        assert answer.unclassified.symbols == []


# ---------------------------------------------------------------------------
# Properties: the classes sum to the total; the grid adds up both ways
# ---------------------------------------------------------------------------

_SYMBOLS = ["AAA", "BBB", "CCC", "Plan fund one", "coin-usd"]
_value = st.decimals(
    min_value=D("-1000"), max_value=D("100000"), places=4, allow_nan=False, allow_infinity=False
)


@st.composite
def _weights(draw: st.DrawFn) -> dict[str, Decimal]:
    """A valid mix: units of 0.0001% over up to four classes, summing to 100."""
    classes = draw(
        st.lists(st.sampled_from(allocation.CLASSES), min_size=1, max_size=4, unique=True)
    )
    cuts = sorted(
        draw(
            st.lists(
                st.integers(0, 1_000_000), min_size=len(classes) - 1, max_size=len(classes) - 1
            )
        )
    )
    bounds = [0, *cuts, 1_000_000]
    return {c: D(bounds[i + 1] - bounds[i]) / 10_000 for i, c in enumerate(classes)}


@st.composite
def _holders(draw: st.DrawFn) -> list[allocation.Holder]:
    out = []
    for _ in range(draw(st.integers(1, 4))):
        lines = [
            allocation.HeldLine(
                symbol,
                None,
                draw(st.one_of(st.none(), _value)),
                draw(st.one_of(st.none(), _value)),
            )
            for symbol in draw(st.lists(st.sampled_from(_SYMBOLS), max_size=5))
        ]
        cash = draw(_value)
        out.append(
            allocation.Holder(
                account_id=uuid.uuid4(),
                tax_treatment=draw(st.sampled_from(("taxable", "tax_deferred", "tax_free"))),
                group=draw(st.sampled_from(("brokerage", "retirement", "other"))),
                cash=cash,
                lines=lines,
            )
        )
    return out


def _counted(line: allocation.HeldLine) -> Decimal:
    """A line's part of its account's total: its value, or with none its
    cash in transit alone (#1389)."""
    if line.value is not None:
        return line.value
    return line.in_transit or D(0)


@settings(max_examples=150, deadline=None)
@given(
    holders=_holders(),
    weights=st.lists(_weights(), min_size=3, max_size=3),
    quantum=st.sampled_from((allocation.QUANTUM, allocation.CENT)),
)
def test_the_classes_and_the_grid_add_up(
    holders: list[allocation.Holder], weights: list[dict[str, Decimal]], quantum: Decimal
) -> None:
    stored = {
        symbol: SecurityMix(
            symbol=symbol, origin="agent", **{c: w.get(c, D(0)) for c in allocation.CLASSES}
        )
        for symbol, w in zip(_SYMBOLS[:3], weights, strict=True)
    }
    answer = allocation.assemble(
        holders, as_of=today(), stored=stored, crypto=frozenset({"COIN-USD"}), quantum=quantum
    )
    exact = sum((h.cash for h in holders), D(0)) + sum(
        (_counted(line) for h in holders for line in h.lines), D(0)
    )
    assert answer.total == exact.quantize(quantum)
    assert sum((c.value for c in answer.classes), D(0)) == answer.total
    for c in answer.classes:
        assert sum((p.value for p in c.parts), D(0)) == c.value
        assert all(p.value == p.value.quantize(quantum) for p in c.parts)
    for by, keys, attribute in (
        ("tax_treatment", ("taxable", "tax_deferred", "tax_free"), "tax_treatment"),
        ("group", ("brokerage", "retirement", "other"), "group"),
    ):
        rows = getattr(answer.location, by)
        totals = answer.location.totals[by]
        for row, c in zip(rows, answer.classes, strict=True):
            assert row.asset_class == c.asset_class
            assert sum((cell.value for cell in row.cells), D(0)) == c.value
        assert sum((t.value for t in totals), D(0)) == answer.total
        for i, key in enumerate(keys):
            assert sum((row.cells[i].value for row in rows), D(0)) == totals[i].value
            column = sum(
                (
                    h.cash + sum((_counted(x) for x in h.lines), D(0))
                    for h in holders
                    if getattr(h, attribute) == key
                ),
                D(0),
            )
            # Each account is rounded once, so a column is within a cent an account.
            accounts = sum(1 for h in holders if getattr(h, attribute) == key)
            assert abs(totals[i].value - column) <= quantum * accounts


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


def test_rest_answers_the_mix(admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as s:
        world = _world(s)
    body = admin_client.get("/investments/allocation").json()
    assert body["total"] == "3680.0000"
    classes = {c["class"]: c for c in body["classes"]}
    assert classes["us_stocks"]["value"] == "1810.0000"
    assert classes["us_stocks"]["parts"][0] == {
        "symbol": "VTI",
        "name": None,
        "value": "1000.0000",
        "share": "27.2",
        "weight": "100.0000",
        "source": "set",
        "origin": "manual",
        "account_id": str(world.taxable),
    }
    assert body["unclassified"]["symbols"][0] == {
        "symbol": PLAN_FUND,
        "name": None,
        "value": "300.0000",
    }
    assert body["location"]["totals"]["group"][1] == {"key": "retirement", "value": "1500.0000"}
    scoped = admin_client.get(
        "/investments/allocation", params={"tax_treatment": "tax_free"}
    ).json()
    assert scoped["total"] == "580.0000"
    account = admin_client.get(
        "/investments/allocation", params={"account": str(world.deferred)}
    ).json()
    assert {c["class"]: c["bar_share"] for c in account["classes"]}["cash"] is None


def test_rest_refuses_a_future_day(admin_client: TestClient) -> None:
    resp = admin_client.get(
        "/investments/allocation", params={"as_of": (today() + timedelta(days=1)).isoformat()}
    )
    assert resp.status_code == 422


def test_rest_needs_only_read_scope(admin_client: TestClient) -> None:
    token = admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]}).json()[
        "token"
    ]
    resp = admin_client.get("/investments/allocation", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# MCP asset_mix: the same figures, fitted to its bound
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


def test_the_tool_answers_what_rest_answers(
    live_server: LiveServer, admin_client: TestClient
) -> None:
    with db.get_sessionmaker()() as s:
        _world(s)
    (answer,) = _mcp_call(live_server.url, _reader(admin_client), [("asset_mix", {})])
    assert answer["total"] == "3680.00"
    assert [(c["class"], c["value"], c["share"], c["holdings"]) for c in answer["classes"]] == [
        ("us_stocks", "1810.00", "49.2", 2),
        ("international_stocks", "540.00", "14.7", 1),
        ("bonds", "135.00", "3.7", 1),
        ("cash", "465.00", "12.6", 2),
        ("crypto", "200.00", "5.4", 1),
        ("other", "50.00", "1.4", 1),
        ("unclassified", "480.00", "13.0", 2),
    ]
    assert answer["unclassified"] == {
        "value": "480.00",
        "share": "13.0",
        "symbols": [
            {"symbol": PLAN_FUND, "value": "300.00"},
            {"symbol": "QUNC", "value": "180.00"},
        ],
        "symbols_omitted": 0,
    }
    assert answer["truncated"] is False
    assert len(json.dumps(answer)) <= allocation_bound()


def allocation_bound() -> int:
    from purser.mcp.tools_holdings import ASSET_MIX_MAX_CHARS

    return ASSET_MIX_MAX_CHARS


def test_the_tool_lists_a_class_and_the_grid(
    live_server: LiveServer, admin_client: TestClient
) -> None:
    with db.get_sessionmaker()() as s:
        _world(s)
    (answer,) = _mcp_call(
        live_server.url,
        _reader(admin_client),
        [("asset_mix", {"asset_class": "cash", "location": "tax_treatment"})],
    )
    assert answer["parts"] == [
        {"value": "450.00", "share": "12.2", "weight": "100", "source": "cash"},
        {"symbol": "TDF", "value": "15.00", "share": "0.4", "weight": "1", "source": "set"},
    ]
    assert answer["parts_omitted"] == 0
    assert "symbols" not in answer["unclassified"]
    grid = answer["location"]
    assert grid["by"] == "tax_treatment"
    assert grid["rows"][0] == {
        "class": "us_stocks",
        "taxable": "1000.00",
        "tax_deferred": "540.00",
        "tax_free": "270.00",
    }
    assert grid["totals"] == {"taxable": "1600.00", "tax_deferred": "1500.00", "tax_free": "580.00"}


def test_the_tool_scopes_like_rest(live_server: LiveServer, admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as s:
        world = _world(s)
    token = _reader(admin_client)
    (by_group, by_account) = _mcp_call(
        live_server.url,
        token,
        [("asset_mix", {"group": "other"}), ("asset_mix", {"account": str(world.deferred)})],
    )
    assert by_group["total"] == "580.00"
    assert by_account["total"] == "1500.00"


def test_long_descriptions_are_fitted_to_the_bound(
    live_server: LiveServer, admin_client: TestClient
) -> None:
    """Twelve 200-character plan-fund descriptions and the grid: as many as
    fit the bound are listed, largest first; the rest are counted."""
    with db.get_sessionmaker()() as s:
        plan = _brokerage(s, "Plan", group="retirement", tax="tax_deferred")
        for i in range(12):
            name = f"Plan fund {i:02d} " + "x" * 187
            assert len(name) == 200
            _feed(s, plan, _ago(1), name, str(1000 - i))
        s.commit()
    (answer,) = _mcp_call(
        live_server.url, _reader(admin_client), [("asset_mix", {"location": "group"})]
    )
    listed = answer["unclassified"]["symbols"]
    assert len(json.dumps(answer)) <= allocation_bound()
    assert 0 < len(listed) < 12
    assert [s["value"] for s in listed] == [f"{1000 - i}.00" for i in range(len(listed))]
    assert answer["unclassified"]["symbols_omitted"] == 12 - len(listed)
    assert answer["truncated"] is True


def test_at_most_twelve_are_listed(live_server: LiveServer, admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as s:
        plan = _brokerage(s, "Plan", group="retirement", tax="tax_deferred")
        for i in range(15):
            _feed(s, plan, _ago(1), f"QF{i:02d}", str(100 + i))
        s.commit()
    (answer,) = _mcp_call(live_server.url, _reader(admin_client), [("asset_mix", {})])
    assert len(answer["unclassified"]["symbols"]) == 12
    assert answer["unclassified"]["symbols"][0]["symbol"] == "QF14"
    assert answer["unclassified"]["symbols_omitted"] == 3
    assert answer["truncated"] is True
    # The next page starts where this one ended (#1345 PR D review): funds an
    # agent cannot classify never hide the ones after them.
    assert answer["unclassified"]["symbols_next_offset"] == 12
    (rest, beyond) = _mcp_call(
        live_server.url,
        _reader(admin_client),
        [("asset_mix", {"offset": 12}), ("asset_mix", {"offset": 20})],
    )
    assert [s["symbol"] for s in rest["unclassified"]["symbols"]] == ["QF02", "QF01", "QF00"]
    assert rest["unclassified"]["symbols_omitted"] == 0
    assert "symbols_next_offset" not in rest["unclassified"]
    assert rest["truncated"] is False
    assert beyond["unclassified"]["symbols"] == []


def test_a_class_is_paged_too(live_server: LiveServer, admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as s:
        plan = _brokerage(s, "Plan", group="retirement", tax="tax_deferred")
        for i in range(14):
            _feed(s, plan, _ago(1), f"QB{i:02d}", str(100 + i))
            _mix(s, f"QB{i:02d}", bonds="100")
        s.commit()
    token = _reader(admin_client)
    (first, second) = _mcp_call(
        live_server.url,
        token,
        [
            ("asset_mix", {"asset_class": "bonds"}),
            ("asset_mix", {"asset_class": "bonds", "offset": 12}),
        ],
    )
    assert first["parts_next_offset"] == 12
    assert [p["symbol"] for p in second["parts"]] == ["QB01", "QB00"]
    assert "parts_next_offset" not in second


def test_rest_validates_the_scope(admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as s:
        world = _world(s)
        checking = ledger.create_account(
            s, name="Checking", type_="checking", path="assets.checking_y", actor_token_id=None
        )
        s.commit()
        checking_id = str(checking.id)
    get = admin_client.get
    assert get("/investments/allocation", params={"account": str(uuid.uuid4())}).status_code == 404
    assert get("/investments/allocation", params={"account": checking_id}).status_code == 422
    both = get("/investments/allocation", params={"account": str(world.free), "group": "other"})
    assert both.status_code == 422 and "its own scope" in both.text


def test_the_tool_validates_the_scope(live_server: LiveServer, admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as s:
        world = _world(s)
        ledger.create_account(
            s, name="Checking", type_="checking", path="assets.checking_z", actor_token_id=None
        )
        s.commit()
    answers = _mcp_call(
        live_server.url,
        _reader(admin_client),
        [
            ("asset_mix", {"account": "assets.checking_z"}),
            ("asset_mix", {"account": str(world.free), "tax_treatment": "tax_free"}),
            ("asset_mix", {"offset": -1}),
        ],
    )
    assert "not an investment account" in answers[0]["error"]
    assert "its own scope" in answers[1]["error"]
    assert "offset cannot be negative" in answers[2]["error"]


def test_the_tools_cents_add_up(live_server: LiveServer, admin_client: TestClient) -> None:
    """Money in cents, each set adding up: the classes to the total, a
    class's holdings to the class, the grid to its rows and columns."""
    with db.get_sessionmaker()() as s:
        plan = _brokerage(s, "Plan", group="retirement", tax="tax_deferred")
        other = _brokerage(s, "Other", group="other", tax="tax_free")
        for account in (plan, other):
            _feed(s, account, _ago(1), "HALF", "100.01")
            _feed(s, account, _ago(1), "THIRD", "0.05")
        _mix(s, "HALF", us_stocks="50", bonds="50")
        _mix(s, "THIRD", us_stocks="33.3333", bonds="33.3333", cash="33.3334")
        s.commit()
    token = _reader(admin_client)
    answer, bonds = _mcp_call(
        live_server.url,
        token,
        [("asset_mix", {"location": "group"}), ("asset_mix", {"asset_class": "bonds"})],
    )
    assert answer["total"] == "200.12"
    assert sum(D(c["value"]) for c in answer["classes"]) == D("200.12")
    grid = answer["location"]
    for row, c in zip(grid["rows"], answer["classes"], strict=True):
        assert sum(D(v) for k, v in row.items() if k != "class") == D(c["value"])
    for key, total in grid["totals"].items():
        assert sum(D(row[key]) for row in grid["rows"]) == D(total)
    [bond_class] = [c for c in bonds["classes"] if c["class"] == "bonds"]
    assert sum(D(p["value"]) for p in bonds["parts"]) == D(bond_class["value"])


# ---------------------------------------------------------------------------
# A target and the drift from it (#1347, decision 373)
# ---------------------------------------------------------------------------


def _target(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    group: str | None = None,
    **weights: str,
) -> None:
    allocation.set_target(
        session,
        account_id=account_id,
        group=group,
        mix={c: D(w) for c, w in weights.items()},
        token=None,
    )
    session.commit()


def _blend_account(session: Session, *, unclassified: str | None = None) -> Account:
    """A feed account holding TDF 1000 (54/36/9/1), and QUNC (no mix) when
    ``unclassified`` gives its value."""
    plan = _brokerage(session, "Plan", group="retirement", tax="tax_deferred")
    _feed(session, plan, _ago(1), "TDF", "1000")
    if unclassified is not None:
        _feed(session, plan, _ago(1), "QUNC", unclassified)
    _mix(session, "TDF", us_stocks="54", international_stocks="36", bonds="9", cash="1")
    session.commit()
    return plan


def _drifts(answer: allocation.AssetMix) -> list[tuple[str, Any, Any, Any, Any]]:
    return [
        (c.asset_class, c.share, c.target_share, c.drift_points, c.drift_value)
        for c in answer.classes
    ]


class TestDrift:
    def test_points_and_dollars_against_a_sixty_forty_target(self, session: Session) -> None:
        _blend_account(session)
        _target(session, us_stocks="60", bonds="40")
        answer = allocation.mix(session)
        assert answer.target is not None
        assert answer.target.weights["us_stocks"] == D(60)
        assert answer.target.account_id is None and answer.target.group is None
        assert _drifts(answer) == [
            ("us_stocks", D("54.0"), D("60.0"), D("-6.0"), D("-60.0000")),
            ("international_stocks", D("36.0"), D("0.0"), D("36.0"), D("360.0000")),
            ("bonds", D("9.0"), D("40.0"), D("-31.0"), D("-310.0000")),
            ("cash", D("1.0"), D("0.0"), D("1.0"), D("10.0000")),
        ]

    def test_drift_points_are_the_shown_share_less_the_shown_target(self, session: Session) -> None:
        _blend_account(session, unclassified="333.33")
        _target(session, us_stocks="33.3333", bonds="33.3333", real_estate="33.3334")
        answer = allocation.mix(session)
        for c in answer.classes:
            if c.asset_class == allocation.UNCLASSIFIED:
                continue
            assert c.share is not None and c.target_share is not None
            assert c.target_share == c.target_share.quantize(D("0.1"))
            assert c.drift_points == c.share - c.target_share

    def test_a_target_class_with_no_holdings_is_listed_at_zero_and_not_located(
        self, session: Session
    ) -> None:
        _blend_account(session)
        _target(session, us_stocks="60", bonds="30", real_estate="10")
        answer = allocation.mix(session)
        classes = _classes(answer)
        estate = classes["real_estate"]
        assert (estate.value, estate.share, estate.holdings, estate.parts) == (
            D(0),
            D("0.0"),
            0,
            [],
        )
        assert estate.bar_share is None
        assert (estate.target_share, estate.drift_points, estate.drift_value) == (
            D("10.0"),
            D("-10.0"),
            D("-100.0000"),
        )
        assert [c.asset_class for c in answer.classes] == [
            "us_stocks",
            "international_stocks",
            "bonds",
            "cash",
            "real_estate",
        ]
        assert "real_estate" not in [r.asset_class for r in answer.location.group]
        assert "real_estate" not in [r.asset_class for r in answer.location.tax_treatment]

    def test_unclassified_has_no_target_and_the_drifts_offset_it(self, session: Session) -> None:
        _blend_account(session, unclassified="100")
        _target(session, us_stocks="60", bonds="40")
        answer = allocation.mix(session)
        unknown = _classes(answer)[allocation.UNCLASSIFIED]
        assert (unknown.target_share, unknown.drift_points, unknown.drift_value) == (
            None,
            None,
            None,
        )
        drift = sum((c.drift_value for c in answer.classes if c.drift_value is not None), D(0))
        assert drift + answer.unclassified.value == 0

    def test_a_total_that_is_not_positive_has_no_drift(self, session: Session) -> None:
        empty = _brokerage(session, "Empty", group="other", tax="tax_free")
        _flat(session, empty, "expenses.fees", "-50", _ago(5))
        session.commit()
        _target(session, account_id=empty.id, us_stocks="100")
        answer = allocation.mix(session, account_id=empty.id)
        assert answer.total == D(-50)
        assert answer.target is not None
        for c in answer.classes:
            assert c.drift_points is None and c.drift_value is None

    def test_no_mix_has_no_target(self, session: Session) -> None:
        answer = allocation.mix(session)
        assert answer.target is None
        assert all(c.target_share is None for c in answer.classes)

    def test_a_target_is_its_scopes_only(self, session: Session) -> None:
        plan = _blend_account(session)
        _target(session, group="retirement", us_stocks="60", bonds="40")
        assert allocation.mix(session).target is None
        assert allocation.mix(session, account_id=plan.id).target is None
        assert allocation.mix(session, tax_treatment="tax_deferred").target is None
        grouped = allocation.mix(session, group="retirement")
        assert grouped.target is not None and grouped.target.group == "retirement"
        assert _classes(grouped)["bonds"].drift_points == D("-31.0")

    def test_a_past_day_has_no_target(self, session: Session) -> None:
        """A target is today's: a past day's mix carries no target or drift,
        and today given as ``as_of`` is today."""
        _blend_account(session)
        _target(session, us_stocks="60", bonds="40")
        past = allocation.mix(session, as_of=_ago(1))
        assert past.target is None
        assert all(
            (c.target_share, c.drift_points, c.drift_value) == (None, None, None)
            for c in past.classes
        )
        assert allocation.mix(session, as_of=today()).target is not None

    def test_a_tax_type_scope_never_has_one(self, session: Session) -> None:
        _blend_account(session)
        _target(session, us_stocks="60", bonds="40")
        answer = allocation.mix(session, tax_treatment="tax_deferred")
        assert answer.target is None
        assert all(c.drift_value is None for c in answer.classes)


@st.composite
def _full_target(draw: st.DrawFn) -> allocation.Target:
    weights = draw(_weights())
    return allocation.Target(
        account_id=None,
        group=None,
        weights={c: weights.get(c, D(0)) for c in allocation.CLASSES},
        origin="manual",
        updated_at=None,
    )


@settings(max_examples=150, deadline=None)
@given(
    holders=_holders(),
    weights=st.lists(_weights(), min_size=3, max_size=3),
    target=_full_target(),
    quantum=st.sampled_from((allocation.QUANTUM, allocation.CENT)),
)
def test_the_drifts_and_the_unclassified_value_add_up_to_zero(
    holders: list[allocation.Holder],
    weights: list[dict[str, Decimal]],
    target: allocation.Target,
    quantum: Decimal,
) -> None:
    stored = {
        symbol: SecurityMix(
            symbol=symbol, origin="agent", **{c: w.get(c, D(0)) for c in allocation.CLASSES}
        )
        for symbol, w in zip(_SYMBOLS[:3], weights, strict=True)
    }
    plain = allocation.assemble(
        holders, as_of=today(), stored=stored, crypto=frozenset({"COIN-USD"}), quantum=quantum
    )
    answer = allocation.with_target(plain, target, quantum=quantum)
    # The location grid and the total are the mix's own.
    assert answer.location == plain.location and answer.total == plain.total
    assert sum((c.value for c in answer.classes), D(0)) == answer.total
    named = {c for c, w in target.weights.items() if w}
    listed = {c.asset_class for c in answer.classes}
    assert named <= listed
    if answer.total <= 0:
        assert all(c.drift_value is None for c in answer.classes)
        return
    drift = D(0)
    for c in answer.classes:
        if c.asset_class == allocation.UNCLASSIFIED:
            assert c.target_share is None and c.drift_value is None
            continue
        assert c.drift_value is not None and c.drift_value == c.drift_value.quantize(quantum)
        assert c.share is not None and c.target_share is not None
        assert c.drift_points == c.share - c.target_share
        drift += c.drift_value
    assert drift + answer.unclassified.value == 0


def test_rest_answers_the_target_and_the_drift(admin_client: TestClient) -> None:
    with db.get_sessionmaker()() as s:
        _blend_account(s, unclassified="100")
        _target(s, us_stocks="60", bonds="30", real_estate="10")
    body = admin_client.get("/investments/allocation").json()
    assert body["target"]["account_id"] is None and body["target"]["group"] is None
    assert body["target"]["mix"] == {
        "us_stocks": "60.0000",
        "bonds": "30.0000",
        "real_estate": "10.0000",
    }
    assert body["target"]["origin"] == "manual" and body["target"]["updated_at"]
    rows = {c["class"]: c for c in body["classes"]}
    assert (
        rows["bonds"]["target_share"],
        rows["bonds"]["drift_points"],
        rows["bonds"]["drift_value"],
    ) == ("30.0", "-21.8", "-240.0000")
    assert rows["real_estate"]["value"] == "0.0000" and rows["real_estate"]["parts"] == []
    assert rows["unclassified"]["target_share"] is None
    assert "real_estate" not in [r["class"] for r in body["location"]["group"]]
    plain = admin_client.get("/investments/allocation", params={"tax_treatment": "taxable"})
    assert plain.json()["target"] is None
    past = admin_client.get("/investments/allocation", params={"as_of": _ago(1).isoformat()})
    assert past.json()["target"] is None
    assert all(c["drift_value"] is None for c in past.json()["classes"])


def test_the_tool_lists_the_target_apart_from_the_classes(
    live_server: LiveServer, admin_client: TestClient
) -> None:
    with db.get_sessionmaker()() as s:
        _blend_account(s, unclassified="100")
        _target(s, us_stocks="60", bonds="30", real_estate="10")
    (answer,) = _mcp_call(live_server.url, _reader(admin_client), [("asset_mix", {})])
    assert "real_estate" not in [c["class"] for c in answer["classes"]]
    assert answer["target"]["scope"] == "all"
    assert answer["target"]["origin"] == "manual"
    assert answer["target"]["classes"] == [
        {
            "class": "us_stocks",
            "target": "60.0",
            "share": "49.1",
            "drift_points": "-10.9",
            "drift_value": "-120.00",
        },
        {
            "class": "international_stocks",
            "target": "0.0",
            "share": "32.7",
            "drift_points": "32.7",
            "drift_value": "360.00",
        },
        {
            "class": "bonds",
            "target": "30.0",
            "share": "8.2",
            "drift_points": "-21.8",
            "drift_value": "-240.00",
        },
        {
            "class": "cash",
            "target": "0.0",
            "share": "0.9",
            "drift_points": "0.9",
            "drift_value": "10.00",
        },
        {
            "class": "real_estate",
            "target": "10.0",
            "share": "0.0",
            "drift_points": "-10.0",
            "drift_value": "-110.00",
        },
        {
            "class": "unclassified",
            "target": None,
            "share": "9.1",
            "drift_points": None,
            "drift_value": None,
        },
    ]


def test_an_eight_class_target_fits_the_bound_beside_long_descriptions(
    live_server: LiveServer, admin_client: TestClient
) -> None:
    with db.get_sessionmaker()() as s:
        plan = _brokerage(s, "Plan", group="retirement", tax="tax_deferred")
        for i in range(12):
            _feed(s, plan, _ago(1), f"Plan fund {i:02d} " + "x" * 187, str(1000 - i))
        s.commit()
        _target(
            s,
            us_stocks="30.1234",
            international_stocks="20.1234",
            bonds="20.1234",
            cash="9.1234",
            real_estate="5.1234",
            commodities="5.1234",
            crypto="5.1234",
            other="5.1362",
        )
    (answer,) = _mcp_call(
        live_server.url, _reader(admin_client), [("asset_mix", {"location": "group"})]
    )
    assert len(answer["target"]["classes"]) == 9
    assert len(json.dumps(answer)) <= allocation_bound()
    assert answer["unclassified"]["symbols"]
