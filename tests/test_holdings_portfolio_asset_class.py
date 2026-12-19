"""The Holdings tab grouped by asset class (#1345, decision 349):
``GET /holdings/portfolio?group_by=asset_class``. One section per class with
a part, then Unclassified; each security's figures scaled to its part per
account line, so a row is the sum of its parts, a security's rows across the
classes sum to the security, and the sections add up to the scope total.

Synthetic accounts, tickers, mixes and amounts; Decimal (as strings)
throughout.
"""

import uuid
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st

from purser import db
from purser.holdings import portfolio as pf
from purser.holdings.summary import HoldingsSummary, SummaryLine, percent
from purser.investments import allocation
from purser.models import SecurityMix
from tests import bank_text
from tests.conftest import today
from tests.test_feed_overlay import _ago, _feed_account, _row
from tests.test_holdings_portfolio_sections import _buy, _manual, _ok, _position, _price, _sym

ZERO = Decimal(0)


def _portfolio(client: TestClient, **query: str) -> dict[str, Any]:
    return _ok(  # type: ignore[no-any-return]
        client.get("/holdings/portfolio", params={"group_by": "asset_class", **query})
    )


def _mix(client: TestClient, symbol: str, **mix: str) -> None:
    _ok(client.put("/investments/allocation/mix", json={"symbol": symbol, "mix": mix}))


def _cash(client: TestClient, account: str, amount: str) -> None:
    category = f"income.deposits_{uuid.uuid4().hex[:8]}"
    _ok(
        client.post(
            "/accounts", json={"name": "Deposits", "type": "category_income", "path": category}
        ),
        201,
    )
    _ok(
        bank_text.post(
            client,
            "/transactions",
            json={
                "account": account,
                "category": category,
                "amount": amount,
                "date": (today() - timedelta(days=3)).isoformat(),
                "description": "Example deposit",
                "status": "posted",
            },
        ),
        201,
    )


def _sections(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["key"]: s for s in body["sections"]}


def _rows(section: dict[str, Any], symbol: str) -> dict[str, Any]:
    [row] = [h for h in section["holdings"] if h["symbol"] == symbol]
    return row  # type: ignore[no-any-return]


def _d(value: str | None) -> Decimal:
    return Decimal(value) if value is not None else ZERO


def test_a_blend_is_split_into_its_classes_and_the_sections_add_up(
    admin_client: TestClient,
) -> None:
    blend, stock, unpriced = _sym("TDF"), _sym("EXC"), _sym("NOP")
    trust = f"Plan trust {uuid.uuid4().hex[:4]}"
    with db.get_sessionmaker()() as session:
        plan = _feed_account(session)
        _row(session, plan.id, _ago(1), blend, "10", "1000", basis="800")
        _row(session, plan.id, _ago(1), stock, "1", "300", basis="200")
        _row(session, plan.id, _ago(1), unpriced, "3", "0")  # no close: no value
        _row(session, plan.id, _ago(1), trust, "1", "0")  # a description: unpriceable
        session.commit()
        plan_id = str(plan.id)
    _cash(admin_client, plan_id, "250.00")
    _mix(admin_client, blend, us_stocks="54", international_stocks="36", bonds="9", cash="1")
    _mix(admin_client, unpriced, us_stocks="100")

    body = _portfolio(admin_client)
    assert body["group_by"] == "asset_class"
    sections = _sections(body)
    assert list(sections) == [
        "us_stocks",
        "international_stocks",
        "bonds",
        "cash",
        "unclassified",
    ]
    [account] = body["accounts"]
    assert sum(_d(s["total"]) for s in body["sections"]) == Decimal(account["total"])

    us = sections["us_stocks"]
    row = _rows(us, blend)
    assert Decimal(row["market_value"]) == Decimal("540")
    assert Decimal(row["cost_basis"]) == Decimal("432")
    assert Decimal(row["unrealized_gain"]) == Decimal("108")
    assert Decimal(row["quantity"]) == Decimal("5.4")
    assert Decimal(row["price"]) == Decimal("100")  # not scaled
    assert Decimal(row["part_pct"]) == 54 and row["mix_from"] == "set"
    assert row["mix_origin"] == "manual"  # set from a browser session
    assert Decimal(row["weight_pct"]) == percent(Decimal("540"), Decimal(account["total"]))
    [part] = row["parts"]
    assert part["account_id"] == plan_id
    assert account["lines"][part["line"]]["symbol"] == blend
    assert Decimal(part["scaled"]["market_value"]) == Decimal("540")
    assert Decimal(part["scaled"]["quantity"]) == Decimal("5.4")
    assert Decimal(part["weight_pct"]) == Decimal(row["weight_pct"])

    # A line with no value is listed in its class, adding nothing.
    nothing = _rows(us, unpriced)
    assert nothing["market_value"] is None and nothing["no_price"] is True
    assert Decimal(nothing["quantity"]) == 3
    assert Decimal(us["total"]) == Decimal("540")
    assert us["account_ids"] == [plan_id]

    cash = sections["cash"]
    assert Decimal(cash["cash"]) == Decimal("250")
    assert Decimal(_rows(cash, blend)["market_value"]) == Decimal("10")
    assert Decimal(cash["total"]) == Decimal("260")
    assert sections["us_stocks"]["cash"] is None

    unclassified = sections["unclassified"]
    assert {h["symbol"] for h in unclassified["holdings"]} == {stock, trust}
    single = _rows(unclassified, stock)
    assert Decimal(single["part_pct"]) == 100 and single["mix_from"] is None
    assert single["mix_origin"] is None
    assert _rows(unclassified, trust)["unpriceable"] is True
    assert Decimal(unclassified["total"]) == Decimal("300")
    assert Decimal(unclassified["unrealized_gain"]) == Decimal("100")

    # The blend's rows across the classes sum to the blend.
    rows = [h for s in body["sections"] for h in s["holdings"] if h["symbol"] == blend]
    assert sum(Decimal(r["market_value"]) for r in rows) == Decimal("1000")
    assert sum(Decimal(r["quantity"]) for r in rows) == Decimal("10")
    assert sum(Decimal(r["unrealized_gain"]) for r in rows) == Decimal("200")


def test_gains_are_derived_after_rounding(admin_client: TestClient) -> None:
    """Thirds of a value and a basis with a ten-thousandth left over: each
    row's gain is its value less its basis, and the rows sum to the fund."""
    fund = _sym("THR")
    with db.get_sessionmaker()() as session:
        one, two = _feed_account(session), _feed_account(session)
        _row(session, one.id, _ago(1), fund, "3", "1000.0001", basis="333.3333")
        _row(session, two.id, _ago(1), fund, "7", "2000.0002", basis="1000.0005")
        session.commit()
    third = "33.3333"
    _mix(admin_client, fund, us_stocks=third, international_stocks=third, bonds="33.3334")

    body = _portfolio(admin_client)
    rows = [h for s in body["sections"] for h in s["holdings"] if h["symbol"] == fund]
    assert len(rows) == 3
    for row in rows:
        assert Decimal(row["unrealized_gain"]) == Decimal(row["market_value"]) - Decimal(
            row["cost_basis"]
        )
        for field in ("market_value", "cost_basis", "unrealized_gain", "quantity"):
            assert Decimal(row[field]) == sum(Decimal(p["scaled"][field]) for p in row["parts"])
        for part in row["parts"]:
            scaled = part["scaled"]
            assert Decimal(scaled["unrealized_gain"]) == Decimal(scaled["market_value"]) - Decimal(
                scaled["cost_basis"]
            )
    assert sum(Decimal(r["market_value"]) for r in rows) == Decimal("3000.0003")
    assert sum(Decimal(r["cost_basis"]) for r in rows) == Decimal("1333.3338")
    assert sum(Decimal(r["quantity"]) for r in rows) == Decimal("10")
    total = sum(Decimal(a["total"]) for a in body["accounts"])
    assert sum(_d(s["total"]) for s in body["sections"]) == total


def test_the_performance_columns_are_scaled_and_the_return_is_not(
    admin_client: TestClient,
) -> None:
    fund = _sym("PRF")
    with db.get_sessionmaker()() as session:
        for opening, end in (("1000", "1237.41"), ("300", "371.23")):
            plan = _feed_account(session)
            _row(session, plan.id, _ago(400), fund, "10", opening, basis=opening)
            _row(session, plan.id, _ago(1), fund, "10", end, basis=opening)
        session.commit()
    _mix(admin_client, fund, us_stocks="54", bonds="46")

    whole = _ok(
        admin_client.get("/holdings/portfolio", params={"group_by": "holding", "period": "1y"})
    )
    [held] = [h for h in whole["sections"][0]["holdings"] if h["symbol"] == fund]
    body = _portfolio(admin_client, period="1y")
    rows = [h for s in body["sections"] for h in s["holdings"] if h["symbol"] == fund]
    assert len(rows) == 2
    assert Decimal(held["performance"]["basis"]) == Decimal("1300")
    for field in ("gain", "basis", "added"):
        assert sum(Decimal(r["performance"][field]) for r in rows) == Decimal(
            held["performance"][field]
        )
    for row in rows:
        perf = row["performance"]
        assert perf["return"] == held["performance"]["return"]  # not scaled
        assert perf["vs_benchmark_points"] == held["performance"]["vs_benchmark_points"]
        for field in ("gain", "basis", "added"):
            assert Decimal(perf[field]) == sum(
                Decimal(p["scaled"]["performance"][field]) for p in row["parts"]
            )
        for part in row["parts"]:
            line = part["scaled"]
            # The gain HoldingPerformance's way, after rounding: the end
            # value less the basis, plus what the shares paid out.
            assert Decimal(line["performance"]["gain"]) == Decimal(line["market_value"]) - Decimal(
                line["performance"]["basis"]
            ) + _d(line["performance"]["paid_out"])
    us = next(r for r in rows if Decimal(r["part_pct"]) == 54)
    assert Decimal(us["performance"]["basis"]) == Decimal("702")  # 54% of 1300
    assert Decimal(us["performance"]["gain"]) == Decimal("166.6656")  # 54% of 308.64
    assert Decimal(us["market_value"]) == Decimal("868.6656")  # 54% of 1608.64


def test_a_lowercase_crypto_symbol_is_crypto(admin_client: TestClient) -> None:
    coin = f"{uuid.uuid4().hex[:3].upper()}-USD"
    _ok(admin_client.put(f"/prices/symbols/{coin}", json={"kind": "crypto"}))
    with db.get_sessionmaker()() as session:
        wallet = _feed_account(session)
        _row(session, wallet.id, _ago(1), coin.lower(), "0.5", "20000")
        session.commit()
    [crypto] = _portfolio(admin_client)["sections"]
    assert crypto["key"] == "crypto"
    [row] = crypto["holdings"]
    assert row["symbol"] == coin.lower() and row["mix_from"] == "crypto"
    assert row["mix_origin"] is None
    assert Decimal(row["part_pct"]) == 100 and Decimal(crypto["total"]) == Decimal("20000")


def test_negative_account_cash_is_a_negative_cash_section(admin_client: TestClient) -> None:
    margin = _manual(admin_client, "Margin", "brokerage")
    idle = _manual(admin_client, "Idle", "brokerage")
    fund = _sym("MRG")
    _buy(admin_client, _position(admin_client, margin, fund, 100), 50, "10", "10")
    _price(admin_client, fund, "10")
    _cash(admin_client, margin, "-40.00")
    _mix(admin_client, fund, us_stocks="100")

    body = _portfolio(admin_client)
    sections = _sections(body)
    assert list(sections) == ["us_stocks", "cash"]
    cash = sections["cash"]
    assert cash["holdings"] == [] and Decimal(cash["cash"]) == Decimal("-40")
    assert Decimal(cash["total"]) == Decimal("-40")
    assert cash["account_ids"] == [margin]  # the idle account has no cash
    assert idle not in sections["us_stocks"]["account_ids"]
    assert sum(_d(s["total"]) for s in body["sections"]) == sum(
        Decimal(a["total"]) for a in body["accounts"]
    )


def test_cash_across_currencies_is_not_added_up(admin_client: TestClient) -> None:
    from purser import ledger

    with db.get_sessionmaker()() as session:
        euros = ledger.create_account(
            session,
            name="Euro broker",
            type_="brokerage",
            path=f"assets.euro_{uuid.uuid4().hex[:10]}",
            currency="EUR",
            actor_token_id=None,
        )
        session.commit()
        euro_id = str(euros.id)
    dollars = _manual(admin_client, "Dollars", "brokerage")
    _cash(admin_client, dollars, "100.00")
    category = f"income.deposits_{uuid.uuid4().hex[:8]}"
    _ok(
        admin_client.post(
            "/accounts",
            json={
                "name": "Euro deposits",
                "type": "category_income",
                "path": category,
                "currency": "EUR",
            },
        ),
        201,
    )
    _ok(
        bank_text.post(
            admin_client,
            "/transactions",
            json={
                "account": euro_id,
                "category": category,
                "amount": "70.00",
                "date": (today() - timedelta(days=3)).isoformat(),
                "description": "Example deposit",
                "status": "posted",
            },
        ),
        201,
    )
    [cash] = _portfolio(admin_client)["sections"]
    assert cash["key"] == "cash"
    assert set(cash["account_ids"]) == {dollars, euro_id}
    assert cash["total"] is None and cash["cash"] is None  # never summed across currencies


# ---------------------------------------------------------------------------
# Properties, on the sections alone (no database)
# ---------------------------------------------------------------------------

SYMBOLS = ("AAA", "BBB", "CCC", "DDD")
_money = st.decimals(min_value=0, max_value=10**6, places=4, allow_nan=False)
_shares = st.decimals(min_value=0, max_value=10**4, places=10, allow_nan=False)


@st.composite
def _weights(draw: st.DrawFn) -> dict[str, Decimal] | str | None:
    """A stored mix (four-place percents adding to 100), crypto, or none."""
    pick = draw(st.integers(0, 3))
    if pick == 0:
        return None
    if pick == 1:
        return "crypto"
    classes = draw(
        st.lists(st.sampled_from(allocation.CLASSES), min_size=1, max_size=4, unique=True)
    )
    cuts = sorted(
        draw(st.lists(st.integers(0, 10**6), min_size=len(classes) - 1, max_size=len(classes) - 1))
    )
    bounds = [0, *cuts, 10**6]
    return {
        c: Decimal(bounds[i + 1] - bounds[i]) / 10**4
        for i, c in enumerate(classes)
        if bounds[i + 1] > bounds[i]
    } or {classes[0]: Decimal(100)}


def _summary_line(
    symbol: str,
    quantity: Decimal,
    value: Decimal | None,
    basis: Decimal | None,
    transit: Decimal | None = None,
) -> SummaryLine:
    """A line as ``summarize`` makes one: cash in transit inside its value
    and outside its gain (decision 104), and a carrier (no shares, only
    cash in transit) with no gain."""
    carrier = not quantity and bool(transit)
    gain = (
        value - (transit or ZERO) - basis
        if value is not None and basis is not None and not carrier
        else None
    )
    return SummaryLine(
        symbol=symbol,
        name=None,
        source="manual" if transit else "feed",
        position_id=None,
        quantity=quantity,
        price=None,
        price_as_of=None,
        price_source=None,
        market_value=value,
        cost_basis=basis,
        unrealized_gain=gain,
        gain_pct=None,
        weight_pct=None,
        in_transit=transit,
        stale_price=False,
        no_price=value is None,
        unpriceable=False,
        value_out_of_range=False,
    )


def _holder(cash: Decimal, *lines: pf.PortfolioLine) -> pf.PortfolioAccount:
    market = sum((pl.line.market_value or ZERO for pl in lines), ZERO)
    summary = HoldingsSummary(
        account_id=uuid.uuid4(),
        as_of=date(2026, 1, 2),
        source="manual",
        closed=False,
        cash=cash,
        cash_weight_pct=None,
        market_value=market,
        cost_basis=None,
        unrealized_gain=None,
        gain_pct=None,
        total=cash + market,
        lines=[pl.line for pl in lines],
        unvested=[],
    )
    return pf.PortfolioAccount(
        account_id=summary.account_id,
        name="Example",
        path="assets.example",
        currency="USD",
        investment_kind="brokerage",
        investment_group="brokerage",
        tax_treatment="taxable",
        summary=summary,
        lines=list(lines),
    )


def _mix_for(mixes: dict[str, Any]) -> Any:
    """``portfolio``'s ``mix_for`` over ``{symbol: weights | "crypto" | None}``."""
    stored = {
        s: SecurityMix(symbol=s, origin="manual", **{c: m.get(c, ZERO) for c in allocation.CLASSES})
        for s, m in mixes.items()
        if isinstance(m, dict)
    }
    crypto = frozenset(s for s, m in mixes.items() if m == "crypto")

    def mix_for(symbol: str) -> allocation.Mix:
        return allocation.mix_of(allocation.mix_key(symbol), stored, crypto)

    return mix_for


def test_cash_in_transit_counts_as_cash() -> None:
    """A trade's cash not yet landed sits inside its line's value (decision
    104) but is cash: the Cash section takes it, the line's other classes
    split only the shares' value, and a carrier line (no shares, only cash
    in transit) sits in Cash alone."""
    blend = pf.PortfolioLine(
        _summary_line("TDF", Decimal(10), Decimal(1000), Decimal(700), Decimal(100)),
        False,
        None,
    )
    carrier = pf.PortfolioLine(
        _summary_line("CAR", ZERO, Decimal(50), None, Decimal(50)), False, None
    )
    account = _holder(Decimal(100), blend, carrier)
    mix_for = _mix_for(
        {
            "TDF": {"us_stocks": Decimal(54), "bonds": Decimal(46)},
            "CAR": {"us_stocks": Decimal(100)},
        }
    )
    sections = {s.key: s for s in pf.sections([account], "asset_class", mix_for)}
    assert list(sections) == ["us_stocks", "bonds", "cash"]

    [us] = sections["us_stocks"].holdings  # the carrier is not here
    assert (us.symbol, us.market_value, us.cost_basis) == ("TDF", Decimal(486), Decimal(378))
    assert us.unrealized_gain == Decimal(108)  # 54% of 900 - 700
    [bonds] = sections["bonds"].holdings
    assert (bonds.market_value, bonds.unrealized_gain) == (Decimal(414), Decimal(92))

    cash = sections["cash"]
    rows = {h.symbol: h for h in cash.holdings}
    assert set(rows) == {"TDF", "CAR"}
    assert (rows["TDF"].market_value, rows["TDF"].quantity) == (Decimal(100), ZERO)
    assert (rows["TDF"].cost_basis, rows["TDF"].unrealized_gain) == (ZERO, ZERO)
    assert rows["TDF"].mix_from == "cash" and rows["TDF"].part_pct is None
    assert rows["CAR"].market_value == Decimal(50) and rows["CAR"].unrealized_gain is None
    assert cash.cash == Decimal(100) and cash.total == Decimal(250)
    assert sum((s.total or ZERO for s in sections.values()), ZERO) == account.summary.total


@st.composite
def _line(draw: st.DrawFn) -> pf.PortfolioLine:
    value = draw(st.one_of(st.none(), _money))
    quantity = draw(_shares)
    transit = None
    if value is not None and draw(st.booleans()):
        transit = draw(st.decimals(min_value=0, max_value=value, places=4, allow_nan=False))
        if not quantity:
            value = transit  # a carrier: only cash in transit
    basis = draw(st.one_of(st.none(), _money))
    line = _summary_line(draw(st.sampled_from(SYMBOLS)), quantity, value, basis, transit)
    gain = line.unrealized_gain
    short = draw(st.one_of(st.none(), _money)) if gain is not None else None
    long = gain - short if short is not None and gain is not None else None
    return pf.PortfolioLine(line, False, None, short_term_gain=short, long_term_gain=long)


@st.composite
def _account(draw: st.DrawFn) -> pf.PortfolioAccount:
    lines = draw(st.lists(_line(), max_size=4))
    cash = draw(st.decimals(min_value=-1000, max_value=10**5, places=2, allow_nan=False))
    market = sum((pl.line.market_value or ZERO for pl in lines), ZERO)
    summary = HoldingsSummary(
        account_id=uuid.uuid4(),
        as_of=date(2026, 1, 2),
        source="feed",
        closed=False,
        cash=cash,
        cash_weight_pct=None,
        market_value=market,
        cost_basis=None,
        unrealized_gain=None,
        gain_pct=None,
        total=cash + market,
        lines=[pl.line for pl in lines],
        unvested=[],
    )
    return pf.PortfolioAccount(
        account_id=summary.account_id,
        name="Example",
        path="assets.example",
        currency="USD",
        investment_kind="brokerage",
        investment_group="brokerage",
        tax_treatment="taxable",
        summary=summary,
        lines=lines,
    )


def _sum(values: list[Decimal | None]) -> Decimal | None:
    known = [v for v in values if v is not None]
    return sum(known, ZERO) if known else None


@settings(max_examples=150, deadline=None)
@given(
    accounts=st.lists(_account(), min_size=1, max_size=3),
    mixes=st.fixed_dictionaries({s: _weights() for s in SYMBOLS}),
)
def test_the_sections_add_up_to_the_scope_and_each_security(
    accounts: list[pf.PortfolioAccount], mixes: dict[str, Any]
) -> None:
    mix_for = _mix_for(mixes)
    sections = pf.sections(accounts, "asset_class", mix_for)
    keys = [s.key for s in sections]
    assert keys == [k for k in (*allocation.CLASSES, allocation.UNCLASSIFIED) if k in keys]
    scope = sum((a.summary.total for a in accounts), ZERO)
    assert sum((s.total or ZERO for s in sections), ZERO) == scope

    # Each class's value, the Allocation tab's way: each line's shares'
    # value (less cash in transit) split by its mix, then the cash in
    # transit and the accounts' cash as cash.
    expected: dict[str, Decimal] = defaultdict(Decimal)
    for account in accounts:
        expected["cash"] += account.summary.cash
        for pl in account.lines:
            value, transit = pl.line.market_value, pl.line.in_transit or ZERO
            if value is None:
                continue
            expected["cash"] += transit
            shares = value - transit
            if shares or pl.line.quantity:
                weights = mix_for(pl.line.symbol).weights
                for cls, part in allocation.split_parts(shares, weights).items():
                    expected[cls] += part
    assert {s.key: s.total for s in sections if s.total} == {c: v for c, v in expected.items() if v}

    # A security's rows across the classes sum to the security.
    whole = {h.symbol: h for h in pf.holdings_across(accounts)}
    across: dict[str, list[pf.PortfolioHolding]] = defaultdict(list)
    for section in sections:
        for row in section.holdings:
            across[row.symbol].append(row)
            # A row is the sum of its scaled parts, and its gain is derived.
            scaled = [p.scaled for p in row.parts]
            assert all(s is not None for s in scaled)
            lines = [s.line for s in scaled if s is not None]
            assert row.quantity == sum((ln.quantity or ZERO for ln in lines), ZERO)
            assert row.market_value == _sum([ln.market_value for ln in lines])
            for ln in lines:
                if ln.unrealized_gain is not None:
                    assert ln.market_value is not None and ln.cost_basis is not None
                    transit = ln.in_transit or ZERO
                    assert ln.unrealized_gain == ln.market_value - transit - ln.cost_basis
        assert section.unrealized_gain == _sum([h.unrealized_gain for h in section.holdings])
    for symbol, rows in across.items():
        held = whole[symbol]
        assert sum((r.quantity for r in rows), ZERO) == held.quantity
        assert _sum([r.market_value for r in rows]) == held.market_value
        assert _sum([r.cost_basis for r in rows]) == held.cost_basis
        assert _sum([r.unrealized_gain for r in rows]) == held.unrealized_gain
        if held.short_term_gain is not None:
            assert _sum([r.short_term_gain for r in rows]) == held.short_term_gain
        if held.long_term_gain is not None:
            assert _sum([r.long_term_gain for r in rows]) == held.long_term_gain
        mix = mix_for(symbol)
        weighed = [r for r in rows if r.part_pct is not None]
        assert {r.part_pct for r in weighed} <= set(mix.weights.values())
        assert {r.mix_from for r in weighed} <= {mix.source}
        # A row with no percent is in Cash by its cash in transit alone.
        assert {r.mix_from for r in rows if r.part_pct is None} <= {"cash"}


# ---------------------------------------------------------------------------
# The cross-check with the Allocation tab's read
# ---------------------------------------------------------------------------


def test_each_section_total_is_the_allocation_class_value(admin_client: TestClient) -> None:
    """For each scope and day, each asset-class section's total equals
    ``allocation.mix``'s value for that class: account cash, a sale's cash
    in transit and a carrier line (all its shares sold, the cash not yet
    landed) included."""
    from purser.holdings import service
    from purser.holdings.portfolio import portfolio
    from tests.test_allocation import _world

    with db.get_sessionmaker()() as session:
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
                quantity=Decimal(quantity),
                price=Decimal(price),
                token=None,
                settle_on=settle,
            )
        session.commit()
        scopes: list[dict[str, Any]] = [
            {},
            {"group": "retirement"},
            {"group": "other"},
            {"tax_treatment": "tax_free"},
            {"account_id": world.taxable},
            {"account_id": world.deferred},
        ]
        carried = False
        for scope in scopes:
            for as_of in (None, _ago(1)):
                held = portfolio(session, group_by="asset_class", as_of=as_of, **scope)
                sections = {s.key: s.total for s in held.sections if s.total}
                mixed = allocation.mix(session, as_of=as_of, **scope)
                classes = {c.asset_class: c.value for c in mixed.classes if c.value}
                assert sections == classes, (scope, as_of)
                carried |= any(
                    pl.line.in_transit and not pl.line.quantity
                    for a in held.accounts
                    for pl in a.lines
                )
        assert carried  # the sale of every QUNC share left a carrier line
