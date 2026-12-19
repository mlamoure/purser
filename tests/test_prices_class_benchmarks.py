"""The blended benchmark's class ETFs (issue #1347, decision 374): the
setting ``price_class_benchmarks`` (environment, ``PUT /config``, audit),
the price job's ``class_benchmark_needs`` and the price status's
``class_benchmarks``. Every provider call goes through an httpx
MockTransport; tickers and closes are synthetic."""

from datetime import date, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import db
from purser.config import Settings
from purser.core.holdings import DEFAULT_CLASS_BENCHMARKS, parse_class_benchmarks
from purser.holdings import prices
from purser.investments.allocation import CLASSES
from purser.models import AuditLog
from tests.conftest import today
from tests.test_crypto_holdings import Exchange, _coin, _configure, _crypto
from tests.test_prices import _client, _hold, _symbol, _tiingo
from tests.test_prices_total_return import _series, _set_benchmarks


@pytest.fixture
def broker(admin_client: TestClient) -> str:
    resp = admin_client.post(
        "/accounts", json={"name": "Broker", "type": "brokerage", "path": "assets.broker"}
    )
    account_id: str = resp.json()["id"]
    resp = admin_client.patch(f"/accounts/{account_id}", json={"holdings_source": "manual"})
    assert resp.status_code == 200, resp.text
    return account_id


def _target(admin_client: TestClient, mix: dict[str, str], **scope: str) -> None:
    resp = admin_client.put("/investments/allocation/target", json={"mix": mix, **scope})
    assert resp.status_code == 200, resp.text


def _class_etfs(admin_client: TestClient, etfs: dict[str, str]) -> dict[str, str]:
    resp = admin_client.put("/config", json={"price_class_benchmarks": etfs})
    assert resp.status_code == 200, resp.text
    found: dict[str, str] = resp.json()["values"]["price_class_benchmarks"]
    return found


class TestTheEnvironment:
    def test_the_defaults(self) -> None:
        assert DEFAULT_CLASS_BENCHMARKS == {
            "us_stocks": "VTI",
            "international_stocks": "VXUS",
            "bonds": "BND",
            "cash": "BIL",
            "real_estate": "VNQ",
        }
        assert Settings().price_class_benchmarks == DEFAULT_CLASS_BENCHMARKS

    def test_set_it_is_the_whole_map(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PURSER_PRICE_CLASS_BENCHMARKS", " bonds = agg ,us_stocks=VTI,")
        assert Settings().price_class_benchmarks == {"us_stocks": "VTI", "bonds": "AGG"}

    def test_empty_means_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PURSER_PRICE_CLASS_BENCHMARKS", "")
        assert Settings().price_class_benchmarks == {}

    @pytest.mark.parametrize(
        ("value", "named"),
        [
            ("stocks=VTI", "'stocks' is not an asset class"),
            ("bonds=not a ticker", "is not a ticker"),
            ("bonds", "'bonds' is not class=SYMBOL"),
            ("bonds=BND,bonds=AGG", "'bonds' is named twice"),
        ],
    )
    def test_a_bad_value_is_a_start_up_error_naming_it(
        self, monkeypatch: pytest.MonkeyPatch, value: str, named: str
    ) -> None:
        monkeypatch.setenv("PURSER_PRICE_CLASS_BENCHMARKS", value)
        with pytest.raises(ValueError, match=named):
            Settings()

    def test_the_parser_keeps_class_order(self) -> None:
        assert list(parse_class_benchmarks({"crypto": "qcoin", "bonds": "BND"}, CLASSES)) == [
            "bonds",
            "crypto",
        ]


class TestTheSetting:
    def test_saved_whole_an_empty_field_clears_a_default(self, admin_client: TestClient) -> None:
        values = admin_client.get("/config").json()["values"]
        assert values["price_class_benchmarks"] == DEFAULT_CLASS_BENCHMARKS
        saved = _class_etfs(
            admin_client,
            {"us_stocks": " qtot ", "bonds": "", "commodities": "qgld"},
        )
        assert saved == {"us_stocks": "QTOT", "commodities": "QGLD"}
        assert "price_class_benchmarks" in admin_client.get("/config").json()["overridden"]
        # Reset to defaults: the five again.
        resp = admin_client.delete("/config/price_class_benchmarks")
        assert resp.json()["values"]["price_class_benchmarks"] == DEFAULT_CLASS_BENCHMARKS

    def test_an_unknown_class_or_a_bad_symbol_is_refused(self, admin_client: TestClient) -> None:
        for body in ({"stocks": "VTI"}, {"bonds": "not a ticker"}):
            resp = admin_client.put("/config", json={"price_class_benchmarks": body})
            assert resp.status_code == 422, body

    def test_the_write_is_audited(self, admin_client: TestClient) -> None:
        _class_etfs(admin_client, {"us_stocks": "QTOT"})
        with db.get_sessionmaker()() as session:
            row = session.execute(
                select(AuditLog)
                .where(AuditLog.action == "config.update")
                .order_by(AuditLog.at.desc())
                .limit(1)
            ).scalar_one()
        assert row.before_after is not None
        assert row.before_after["before"] == {"price_class_benchmarks": None}
        assert row.before_after["after"] == {"price_class_benchmarks": {"us_stocks": "QTOT"}}

    def test_a_reader_cannot_change_it(self, admin_client: TestClient) -> None:
        reader = admin_client.post("/tokens", json={"name": "r", "scopes": ["read"]}).json()
        resp = admin_client.put(
            "/config",
            json={"price_class_benchmarks": {}},
            headers={"Authorization": f"Bearer {reader['token']}"},
        )
        assert resp.status_code == 403


class TestTheJob:
    @pytest.mark.usefixtures("no_benchmarks")
    def test_only_the_classes_a_stored_target_weights_are_asked(
        self, broker: str, admin_client: TestClient
    ) -> None:
        """With the benchmark list empty, the job still asks the class ETFs
        of the classes a target weights, after the held symbols, and no
        other class's."""
        _tiingo(admin_client)
        held = _symbol()
        _hold(broker, held, "1", days_ago=40)
        stocks, bonds, unused = _symbol(), _symbol(), _symbol()
        _class_etfs(admin_client, {"us_stocks": stocks, "bonds": bonds, "cash": unused})
        with db.get_sessionmaker()() as session:
            assert prices.class_benchmark_needs(session, today=today()) == {}
        _target(admin_client, {"us_stocks": "60", "bonds": "40"}, group="retirement")
        with db.get_sessionmaker()() as session:
            needs = prices.class_benchmark_needs(session, today=today())
            assert list(needs) == [stocks, bonds]
            (first, last), *_ = needs[stocks]
            assert first <= today() - timedelta(days=47) and last == today()
            wanted = prices.all_needs(session, today=today())
        assert {stocks, bonds} <= wanted.later and unused not in wanted.ranges
        assert sorted(wanted.ranges, key=wanted.order)[-2:] == sorted([stocks, bonds])
        asked: list[str] = []
        ok = _series(lambda d: "1")

        def handler(request: httpx.Request) -> httpx.Response:
            asked.append(request.url.path.split("/")[3].upper())
            return ok(request)

        prices.run_fetch(today=today(), client=_client(handler))
        assert asked[0] == held and set(asked[1:]) == {stocks, bonds}

    def test_none_without_a_securities_provider(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _hold(broker, _symbol(), "1", days_ago=5)
        _target(admin_client, {"us_stocks": "100"})
        with db.get_sessionmaker()() as session:
            assert prices.class_benchmark_needs(session, today=today()) == {}

    @pytest.mark.usefixtures("no_benchmarks")
    def test_a_crypto_typed_class_etf_goes_to_the_crypto_provider(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _configure(admin_client)
        coin = _coin()
        _class_etfs(admin_client, {"us_stocks": "QSTOCK", "crypto": coin})
        _crypto(admin_client, coin)
        _hold(broker, _symbol(), "1", days_ago=5)
        _target(admin_client, {"us_stocks": "90", "crypto": "10"})
        exchange = Exchange()
        prices.run_fetch(today=today(), client=_client(exchange))
        coin_hosts = {r.url.host for r in exchange.seen if coin in r.url.path}
        assert coin_hosts == {"api.exchange.coinbase.com"}


class TestTheStatus:
    def test_each_class_etf_with_its_newest_close_and_whether_it_is_used(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _set_benchmarks(admin_client, [])
        _tiingo(admin_client)
        _hold(broker, _symbol(), "1", days_ago=20)
        stocks, bonds = _symbol(), _symbol()
        _class_etfs(admin_client, {"us_stocks": stocks, "bonds": bonds, "real_estate": "Q.INDX"})
        _target(admin_client, {"us_stocks": "100"})
        prices.run_fetch(today=today(), client=_client(_series(lambda d: "1")))
        body = admin_client.get("/prices/status").json()
        rows = {r["class"]: r for r in body["class_benchmarks"]}
        assert list(rows) == ["us_stocks", "bonds", "real_estate"]
        assert rows["us_stocks"]["symbol"] == stocks and rows["us_stocks"]["in_use"] is True
        newest = date.fromisoformat(rows["us_stocks"]["price_as_of"])
        assert newest >= today() - timedelta(days=4)
        assert rows["bonds"]["price_as_of"] is None and rows["bonds"]["in_use"] is False
        assert rows["real_estate"]["price_only"] is True
