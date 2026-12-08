"""Crypto holdings (#1211, decision 239): a crypto type on the symbol,
quantities and prices to 10 decimal places, daily closes from Coinbase.

Every provider call goes through an httpx MockTransport routed by host;
tickers, quantities and closes are synthetic.
"""

import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import db, inert
from purser.core import holdings as core
from purser.holdings import prices
from purser.holdings.providers import CoinbaseProvider, PriceFetchError, coinbase_pair
from purser.models import AuditLog, SecuritySetting
from tests.conftest import PinnedClock, today
from tests.test_prices import FAKE_KEY, _client, _closes, _hold, _stored


@pytest.fixture
def broker(admin_client: TestClient) -> str:
    resp = admin_client.post(
        "/accounts", json={"name": "Exchange", "type": "brokerage", "path": "assets.exchange"}
    )
    account_id: str = resp.json()["id"]
    resp = admin_client.patch(f"/accounts/{account_id}", json={"holdings_source": "manual"})
    assert resp.status_code == 200, resp.text
    return account_id


def _coin() -> str:
    return f"C{uuid.uuid4().hex[:5].upper()}"


def _epoch(day: date) -> int:
    return int(datetime.combine(day, time(), UTC).timestamp())


def _candles(*rows: tuple[date, str]) -> str:
    """A Coinbase-shaped body: [time, low, high, open, close, volume], newest
    first, every number a JSON number (the parser must read them as
    Decimal)."""
    ordered = sorted(rows, reverse=True)
    return "[" + ",".join(f"[{_epoch(d)},1.5,2.5,1.75,{c},12.25]" for d, c in ordered) + "]"


class Exchange:
    """A MockTransport handler routed by host: Coinbase answers a close for
    every day of each page asked (``close``), Tiingo answers ``tiingo``."""

    def __init__(self, close: str = "45000.12345678", tiingo: str = "31.5") -> None:
        self.close = close
        self.tiingo = tiingo
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.url.host == "api.exchange.coinbase.com":
            start = date.fromisoformat(request.url.params["start"][:10])
            end = date.fromisoformat(request.url.params["end"][:10])
            days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
            assert len(days) <= 301  # Coinbase refuses more than 300 aggregations
            return httpx.Response(200, text=_candles(*((d, self.close) for d in days)))
        start = date.fromisoformat(request.url.params["startDate"])
        end = date.fromisoformat(request.url.params["endDate"])
        days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
        return httpx.Response(200, text=_closes(*((d, self.tiingo) for d in days)))

    def hosts(self) -> list[str]:
        return [r.url.host for r in self.seen]

    def paths(self) -> list[str]:
        return [r.url.path for r in self.seen]


def _configure(admin_client: TestClient, *, tiingo: bool = True, crypto: bool = True) -> None:
    body: dict[str, str] = {"price_crypto_provider": "coinbase" if crypto else "none"}
    if tiingo:
        body |= {"price_provider": "tiingo", "price_api_key": FAKE_KEY}
    resp = admin_client.put("/config", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["values"]["price_crypto_provider"] == body["price_crypto_provider"]


def _crypto(admin_client: TestClient, symbol: str, **extra: object) -> dict[str, object]:
    resp = admin_client.put(f"/prices/symbols/{symbol}", json={"kind": "crypto", **extra})
    assert resp.status_code == 200, resp.text
    return resp.json()  # type: ignore[no-any-return]


class TestPrecision:
    def test_eight_and_ten_places_fit_eleven_do_not(self) -> None:
        assert core.check_quantity(Decimal("0.12345678")) == Decimal("0.12345678")
        assert core.check_price(Decimal("0.0000012345")) == Decimal("0.0000012345")
        with pytest.raises(ValueError, match="more than 10 decimal places"):
            core.check_quantity(Decimal("0.12345678901"))
        with pytest.raises(ValueError, match="out of range"):
            core.check_quantity(Decimal("1e14"))
        assert core.check_quantity(Decimal("99999999999999.9999999999"))

    def test_a_split_rounds_to_six_places(self) -> None:
        # A split keeps six places (SPLIT_QUANT): stored histories replay.
        assert core.split_quantity(Decimal("1"), 1, 3) == Decimal("0.333333")
        assert core.split_quantity(Decimal("12.345673"), 3, 2) == Decimal("18.518510")

    def test_the_value_of_ten_place_figures_is_exact(self) -> None:
        # 24 significant digits times 24: inside the 60-digit context.
        quantity = Decimal("12345678901234.1234567891")
        close = Decimal("0.0000000001")
        assert core.market_value(quantity, close) == Decimal("1234.5679")


def _event(day: date, kind: str, quantity: str, n: int, **kw: object) -> core.Event:
    return core.Event(
        id=uuid.UUID(int=n),
        occurred_on=day,
        created_at=datetime(2020, 1, 1, 0, 0, n, tzinfo=UTC),
        kind=kind,
        quantity=Decimal(quantity),
        **kw,  # type: ignore[arg-type]
    )


class TestSplitHistoriesStoredAtSixPlaces:
    """Histories stored before ten places replay exactly (decision 239): a
    split's own rounding stays at six places, so the events recorded after
    it, entered against its six-place result, still empty the position."""

    D1, D2, D3 = date(2020, 1, 2), date(2021, 1, 4), date(2022, 1, 3)

    @pytest.mark.parametrize(
        "history",
        [
            # 2 shares, 1:3 reverse split, the whole 0.666667 left cashed in lieu.
            [
                ("buy", "2", "10"),
                ("split", "0", (1, 3)),
                ("sell", "0.666667", "29.250000"),
            ],
            # 10 shares, 1:3 reverse split, 0.333333 in lieu, then the 3 left sold.
            [
                ("buy", "10", "9"),
                ("split", "0", (1, 3)),
                ("sell", "0.333333", "37.020037"),
                ("sell", "3", "40"),
            ],
            # 12.345673 shares, 3:2 split, then the 18.518510 shown sold.
            [
                ("buy", "12.345673", "10"),
                ("split", "0", (3, 2)),
                ("sell", "18.518510", "20"),
            ],
        ],
    )
    def test_a_split_then_a_sale_of_every_share_shown_ends_at_zero(
        self, history: list[tuple[str, str, object]]
    ) -> None:
        days = [self.D1, self.D2, self.D2, self.D3]
        events = []
        for n, (kind, quantity, extra) in enumerate(history, start=1):
            if kind == "split":
                assert isinstance(extra, tuple)
                events.append(_event(days[n - 1], kind, quantity, n, split=extra))
            else:
                assert isinstance(extra, str)
                events.append(_event(days[n - 1], kind, quantity, n, price=Decimal(extra)))
        points = core.quantity_timeline(events)  # no NegativeQuantity
        assert points[-1].quantity == 0
        assert all(p.quantity >= 0 for p in points)


def test_a_linked_lots_six_place_basis_still_matches_its_buy() -> None:
    """A lot captured with a basis per share at six places (33.333333) is
    the purchase of a buy of 3 at that price, cost 100.0000: the match is
    the cost, not a ten-place quotient (decision 239), so the lot keeps the
    buy's cost and its basis does not shift."""
    from purser.core import lots as core_lots

    lot = core_lots.LotFact(
        id=uuid.UUID(int=1),
        acquired_on=date(2024, 1, 2),
        effective_on=date(2024, 2, 1),
        quantity=Decimal("3"),
        cost_basis=Decimal("100.0000"),
        basis_per_share=Decimal("33.333333"),
        ordinal=1,
        adopted=True,
    )
    buy = _event(date(2024, 1, 2), "buy", "3", 2, price=Decimal("33.333333"))
    linked = core_lots.as_purchase(lot, buy)
    assert linked.purchase is not None
    assert linked.purchase.bought_cost == Decimal("100.0000")

    # A large lot too: 3000 at 3.333333 plus a 0.001 fee costs 10000.0000,
    # and its six-place basis per share (3.333333) is that cost's.
    big = replace(
        lot,
        quantity=Decimal("3000"),
        cost_basis=Decimal("10000.0000"),
        basis_per_share=Decimal("3.333333"),
    )
    big_buy = _event(date(2024, 1, 2), "buy", "3000", 2, price=Decimal("3.333333"))
    big_buy = replace(big_buy, fees=Decimal("0.001"))
    linked = core_lots.as_purchase(big, big_buy)
    assert linked.purchase is not None
    assert linked.purchase.bought_cost == Decimal("10000.0000")
    # A different price is not the lot's purchase cost.
    other = _event(date(2024, 1, 2), "buy", "3000", 2, price=Decimal("3.4"))
    assert core_lots.as_purchase(big, other).purchase.bought_cost is None


class TestCoinbasePair:
    @pytest.mark.parametrize(
        ("symbol", "alias", "pair"),
        [
            ("BAT", None, "BAT-USD"),
            ("BTC-USD", None, "BTC-USD"),
            ("BITCOIN", "btc-usd", "BTC-USD"),
            ("BITCOIN", " ", "BITCOIN-USD"),
        ],
    )
    def test_alias_then_pair_then_usd(self, symbol: str, alias: str | None, pair: str) -> None:
        assert coinbase_pair(symbol, alias) == pair

    @pytest.mark.parametrize(("symbol", "alias"), [("ETH-EUR", None), ("ETH", "ETH-BTC")])
    def test_another_quote_currency_is_refused(self, symbol: str, alias: str | None) -> None:
        with pytest.raises(ValueError, match="only USD pairs"):
            coinbase_pair(symbol, alias)


class TestCoinbaseProvider:
    def test_reads_the_close_of_each_utc_day_as_decimal(self) -> None:
        seen: list[httpx.Request] = []
        day = today() - timedelta(days=3)

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                text=_candles((day, "45000.12345678"), (day - timedelta(days=1), "1e30")),
            )

        closes = CoinbaseProvider(client=_client(handler), pause=lambda _s: None).closes(
            "BTC-USD", day - timedelta(days=1), day
        )
        assert list(closes) == [(day, Decimal("45000.1234567800"))]
        assert closes.dropped == 1
        request = seen[0]
        assert request.url.path == "/products/BTC-USD/candles"
        assert request.url.params["granularity"] == "86400"
        assert "Authorization" not in request.headers
        assert "Purser" in request.headers["User-Agent"]

    def test_never_asks_for_the_open_utc_day(self, pinned_clock: PinnedClock) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, text=_candles((today(), "1"), (today(), "2")))

        provider = CoinbaseProvider(client=_client(handler), pause=lambda _s: None)
        assert list(provider.closes("BTC", today(), today())) == []
        assert seen == []  # nothing settled to ask for
        provider.closes("BTC", today() - timedelta(days=5), today())
        assert seen[0].url.params["end"] == f"{(today() - timedelta(days=1)).isoformat()}T00:00:00Z"

    def test_pages_a_long_window_politely(self) -> None:
        exchange = Exchange()
        pauses: list[float] = []
        end = today() - timedelta(days=1)
        start = end - timedelta(days=1000)
        closes = CoinbaseProvider(client=_client(exchange), pause=pauses.append).closes(
            "ETH", start, end
        )
        assert len(exchange.seen) == 4  # 1001 days in pages of 300
        assert pauses == [CoinbaseProvider.PAGE_PAUSE_SECONDS] * 3
        assert [d for d, _c in closes] == [start + timedelta(days=n) for n in range(1001)]
        assert exchange.seen[0].url.path == "/products/ETH-USD/candles"

    @pytest.mark.parametrize(
        ("status", "reason"), [(404, "not found"), (429, "rate limited"), (400, "refused")]
    )
    def test_failures(self, status: int, reason: str) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, text='{"message":"NotFound"}')

        with pytest.raises(PriceFetchError) as raised:
            CoinbaseProvider(client=_client(handler)).closes(
                "NOPE-USD", today() - timedelta(days=3), today()
            )
        assert (raised.value.status, raised.value.reason) == (status, reason)

    def test_an_inert_copy_calls_out_to_no_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("no request from an inert copy")

        monkeypatch.setattr(inert, "active", lambda: True)
        with pytest.raises(inert.InertError):
            CoinbaseProvider(client=_client(handler)).closes(
                "BTC", today() - timedelta(days=3), today()
            )

    def test_the_probe_asks_for_btc_usd_with_no_key(self, admin_client: TestClient) -> None:
        exchange = Exchange()
        result = prices.probe_provider("coinbase", client=_client(exchange))
        assert result.ok and result.provider == "coinbase"
        assert exchange.paths() == ["/products/BTC-USD/candles"]


class TestSymbolType:
    def test_an_existing_symbol_is_made_crypto_and_back(
        self, broker: str, admin_client: TestClient
    ) -> None:
        coin = _coin()
        _hold(broker, coin, "0.12345678", days_ago=400)
        body = _crypto(admin_client, coin)
        assert body == {"symbol": coin, "skip_providers": False, "aliases": {}, "kind": "crypto"}
        listed = admin_client.get("/prices/symbols").json()
        assert {"symbol": coin, "skip_providers": False, "aliases": {}, "kind": "crypto"} in listed
        positions = admin_client.get(f"/accounts/{broker}/positions").json()
        (position,) = [p for p in positions if p["symbol"] == coin]
        assert position["kind"] == "crypto"
        assert position["quantity"] == "0.1234567800"  # the column's ten places
        summary = admin_client.get(f"/accounts/{broker}/holdings/summary").json()
        assert [line["kind"] for line in summary["lines"] if line["symbol"] == coin] == ["crypto"]
        # An alias PUT that leaves kind out keeps the type.
        resp = admin_client.put(
            f"/prices/symbols/{coin}", json={"aliases": {"coinbase": "btc-usd"}}
        )
        assert resp.json()["kind"] == "crypto"
        assert resp.json()["aliases"] == {"coinbase": "BTC-USD"}
        with db.get_sessionmaker()() as session:
            actions = [
                (a.before_after or {}).get("after")
                for a in session.execute(
                    select(AuditLog).where(AuditLog.action == "price.symbol_settings")
                ).scalars()
            ]
        assert any(a and a.get("kind") == "crypto" for a in actions)
        # Back at the defaults the row goes.
        assert admin_client.delete(f"/prices/symbols/{coin}").json()["kind"] == "security"
        with db.get_sessionmaker()() as session:
            assert session.get(SecuritySetting, coin) is None

    def test_a_non_usd_pair_is_refused(self, admin_client: TestClient) -> None:
        resp = admin_client.put("/prices/symbols/ETH-EUR", json={"kind": "crypto"})
        assert resp.status_code == 422 and "only USD pairs" in resp.text
        resp = admin_client.put(
            "/prices/symbols/ETHER",
            json={"kind": "crypto", "aliases": {"coinbase": "ETH-BTC"}},
        )
        assert resp.status_code == 422 and "only USD pairs" in resp.text

    def test_a_new_holding_is_recorded_as_crypto_in_one_call(
        self, broker: str, admin_client: TestClient
    ) -> None:
        resp = admin_client.post(
            f"/accounts/{broker}/positions",
            json={"symbol": "btc-usd", "quantity": "0.12345678", "kind": "crypto"},
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["kind"] == "crypto"
        assert Decimal(resp.json()["quantity"]) == Decimal("0.12345678")
        # Eleven places is more than the column holds.
        resp = admin_client.post(
            f"/accounts/{broker}/positions",
            json={"symbol": "ETH-USD", "quantity": "1.12345678901", "kind": "crypto"},
        )
        assert resp.status_code == 422


class TestRouting:
    def test_a_crypto_symbol_goes_only_to_coinbase_and_a_security_never(
        self, broker: str, admin_client: TestClient
    ) -> None:
        """``BTC`` is an ETF ticker too: typed crypto it is asked of Coinbase
        as BTC-USD, never of Tiingo; the security beside it never of
        Coinbase."""
        _configure(admin_client)
        coin, fund = _coin(), f"F{uuid.uuid4().hex[:5].upper()}"
        _hold(broker, coin, "0.5", days_ago=5)
        _hold(broker, fund, "10", days_ago=5)
        _crypto(admin_client, coin)
        exchange = Exchange()
        result = prices.run_fetch(today=today(), client=_client(exchange))
        assert result.failed == [] and result.crypto_skipped is None
        coin_paths = [r.url.path for r in exchange.seen if coin in r.url.path]
        fund_paths = [r.url.path for r in exchange.seen if fund.lower() in r.url.path.lower()]
        assert coin_paths == [f"/products/{coin}-USD/candles"]
        assert all(
            r.url.host == "api.tiingo.com" for r in exchange.seen if r.url.path in fund_paths
        )
        assert fund_paths and all("candles" not in p for p in fund_paths)
        assert {s for _d, _c, s in _stored(coin)} == {"coinbase"}
        assert {s for _d, _c, s in _stored(fund)} == {"tiingo"}

    def test_crypto_with_only_coinbase_configured_fetches_weekends_too(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _configure(admin_client, tiingo=False)
        coin = _coin()
        _hold(broker, coin, "2.0000000001", days_ago=10)
        _crypto(admin_client, coin)
        exchange = Exchange(close="0.0000012345")
        result = prices.run_fetch(today=today(), client=_client(exchange))
        assert result.skipped is None  # no stock or fund needs a price: nothing missed
        assert result.crypto_skipped is None and result.fetched > 0
        stored = _stored(coin)
        days = {d for d, _c, _s in stored}
        # Every day from a week before the first held day through yesterday,
        # Saturdays and Sundays included; today's UTC day is still open.
        first = today() - timedelta(days=17)
        assert days == {first + timedelta(days=n) for n in range(17)}
        assert any(d.weekday() >= 5 for d in days)
        assert {c for _d, c, _s in stored} == {Decimal("0.0000012345")}
        position = admin_client.get(f"/accounts/{broker}/positions").json()
        (line,) = [p for p in position if p["symbol"] == coin]
        assert line["price_source"] == "coinbase"
        assert line["market_value"] == "0.0000"  # 2.0000000001 x 0.0000012345
        assert exchange.hosts() == ["api.exchange.coinbase.com"]
        # The next run asks for nothing new.
        again = Exchange()
        prices.run_fetch(today=today(), client=_client(again))
        assert again.seen == []

    def test_crypto_prices_off_fetch_nothing_and_say_so(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _configure(admin_client, crypto=False)
        coin = _coin()
        _hold(broker, coin, "1", days_ago=5)
        _crypto(admin_client, coin)
        exchange = Exchange()
        resp = admin_client.post("/prices/fetch")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["crypto_provider"] == "none"
        assert body["crypto_skipped"] == "crypto prices are off (Settings, Market data)"
        result = prices.run_fetch(today=today(), client=_client(exchange))
        assert [r for r in exchange.seen if coin.lower() in str(r.url).lower()] == []
        assert result.crypto_skipped is not None
        status = admin_client.get("/prices/status").json()
        assert status["crypto_provider"] == "none"
        (row,) = [s for s in status["symbols"] if s["symbol"] == coin]
        assert row == {
            "symbol": coin,
            "close": None,
            "price_as_of": None,
            "source": None,
            "stale": True,
            "kind": "crypto",
        }

    def test_a_coin_coinbase_does_not_list_is_priced_by_hand(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _configure(admin_client, tiingo=False)
        coin = _coin()
        _hold(broker, coin, "3", days_ago=10)
        _crypto(admin_client, coin)

        def missing(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text='{"message":"NotFound"}')

        result = prices.run_fetch(today=today(), client=_client(missing))
        assert [f["reason"] for f in result.failed] == ["not found"]
        day = (today() - timedelta(days=1)).isoformat()
        resp = admin_client.post("/prices", json={"symbol": coin, "date": day, "close": "0.25"})
        assert resp.status_code == 200, resp.text
        (line,) = [
            p
            for p in admin_client.get(f"/accounts/{broker}/positions").json()
            if p["symbol"] == coin
        ]
        assert (line["price_source"], line["market_value"]) == ("manual", "0.7500")

    def test_a_type_change_drops_the_old_kinds_provider_closes(
        self, broker: str, admin_client: TestClient
    ) -> None:
        """A symbol held as a security and priced by Tiingo (an ETF ticker)
        made crypto: Tiingo's closes go in the same write, so they never
        value the coin; a manual close stays; the holder is re-projected and
        the audit row counts what went. Back to a security, Coinbase's go."""
        _configure(admin_client)
        coin = _coin()
        _hold(broker, coin, "2", days_ago=5)
        prices.run_fetch(today=today(), client=_client(Exchange(tiingo="31.5")))
        manual_day = (today() - timedelta(days=4)).isoformat()
        resp = admin_client.post("/prices", json={"symbol": coin, "date": manual_day, "close": "7"})
        assert resp.status_code == 200, resp.text
        assert {s for _d, _c, s in _stored(coin)} == {"tiingo", "manual"}
        (line,) = [
            p
            for p in admin_client.get(f"/accounts/{broker}/positions").json()
            if p["symbol"] == coin
        ]
        assert line["price_source"] == "tiingo"

        _crypto(admin_client, coin)
        assert {s for _d, _c, s in _stored(coin)} == {"manual"}
        (line,) = [
            p
            for p in admin_client.get(f"/accounts/{broker}/positions").json()
            if p["symbol"] == coin
        ]
        assert (line["price_source"], line["market_value"]) == ("manual", "14.0000")
        with db.get_sessionmaker()() as session:
            audit = session.execute(
                select(AuditLog)
                .where(AuditLog.action == "price.symbol_settings")
                .order_by(AuditLog.at.desc())
                .limit(1)
            ).scalar_one()
            dropped = (audit.before_after or {})["after"]["provider_closes_dropped"]
        assert set(dropped["sources"]) == {"tiingo"}
        assert dropped["closes"] == dropped["sources"]["tiingo"] > 0

        prices.run_fetch(today=today(), client=_client(Exchange()))
        assert "coinbase" in {s for _d, _c, s in _stored(coin)}
        resp = admin_client.put(f"/prices/symbols/{coin}", json={"kind": "security"})
        assert resp.status_code == 200, resp.text
        assert {s for _d, _c, s in _stored(coin)} == {"manual"}

    def test_a_symbol_retyped_mid_run_stores_nothing(
        self, broker: str, admin_client: TestClient
    ) -> None:
        """The run read the symbol as crypto; it was made a security before
        its closes were stored: Coinbase's closes are not kept."""
        _configure(admin_client, tiingo=False)
        coin = _coin()
        _hold(broker, coin, "1", days_ago=5)
        _crypto(admin_client, coin)
        exchange = Exchange()

        def retyping(request: httpx.Request) -> httpx.Response:
            with db.get_sessionmaker()() as session:
                prices.set_symbol_kind(session, coin, "security", token=None)
                session.commit()
            return exchange(request)

        prices.run_fetch(today=today(), client=_client(retyping))
        assert _stored(coin) == []


class TestConfig:
    def test_the_setting_is_off_by_default_and_takes_coinbase_only(
        self, admin_client: TestClient
    ) -> None:
        values = admin_client.get("/config").json()["values"]
        assert values["price_crypto_provider"] == "none"
        assert (
            admin_client.put("/config", json={"price_crypto_provider": "tiingo"}).status_code == 422
        )
        resp = admin_client.put("/config", json={"price_crypto_provider": "coinbase"})
        assert resp.json()["values"]["price_crypto_provider"] == "coinbase"
        assert "price_crypto_provider" in resp.json()["overridden"]
