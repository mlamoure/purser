"""Twelve Data as a price provider (DESIGN section 8.3).

Every provider call goes through an httpx MockTransport. The bodies are
excerpts recorded from the live API (public closes, no key in them): strings
for every price, newest row first, the default series split adjusted. Keys and
symbols are synthetic.
"""

import json
import uuid
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from purser import appsettings, db
from purser.holdings import prices, providers
from purser.holdings.providers import PriceFetchError, TwelveDataProvider
from tests.conftest import today
from tests.test_prices import _client, _hold, _stored
from tests.test_prices import broker as broker_fixture

pytestmark = pytest.mark.usefixtures("no_benchmarks")

broker = broker_fixture  # the shared fixture, under the name the tests ask for

TD_KEY = "twelvedata-test-key-not-real-0123456789"
META = (
    '"meta":{"symbol":"NVDA","interval":"1day","currency":"USD",'
    '"exchange_timezone":"America/New_York","exchange":"NASDAQ","type":"Common Stock"}'
)


def _body(*rows: tuple[str, str]) -> str:
    """A time_series body: (date, close) rows, newest first, string prices."""
    values = ",".join(
        f'{{"datetime":"{d}","open":"1.00000","high":"1.00000","low":"1.00000",'
        f'"close":"{c}","volume":"100"}}'
        for d, c in rows
    )
    return f'{{{META},"values":[{values}],"status":"ok"}}'


# NVDA across its 10-for-1 split on 2024-06-10, recorded from the API.
NVDA_NONE = _body(
    ("2024-06-11", "120.91000"),
    ("2024-06-10", "121.79000"),
    ("2024-06-07", "1208.88000"),
    ("2024-06-06", "1209.98001"),
)
NVDA_ALL = _body(
    ("2024-06-11", "120.38434"),
    ("2024-06-10", "121.25056"),
    ("2024-06-07", "120.35255"),
    ("2024-06-06", "120.46207"),
)
NO_DATA = (
    '{"code":400,"message":"No data is available on the specified dates. Try setting '
    'different start/end dates.","status":"error","meta":{"symbol":"NVDA","interval":"1day"}}'
)
MINUTE = (
    '{"code":429,"message":"You have run out of API credits for the current minute. 9 API '
    'credits were used, with the current limit being 8. Wait for the next minute.",'
    '"status":"error"}'
)
DAILY = (
    '{"code":429,"message":"You have run out of API credits for the day. 801 API credits '
    'were used, with the current limit being 800.","status":"error"}'
)


class Clock:
    """A fake monotonic clock whose pause advances it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.pauses: list[float] = []

    def __call__(self) -> float:
        return self.now

    def pause(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += seconds


def _provider(
    handler: Callable[[httpx.Request], httpx.Response], clock: Clock | None = None
) -> TwelveDataProvider:
    clock = clock or Clock()
    return TwelveDataProvider(
        TD_KEY, client=_client(handler), pause=clock.pause, now=clock, wall=clock
    )


def _by_adjust(none: str, all_: str, seen: list[httpx.Request] | None = None):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, text=none if request.url.params["adjust"] == "none" else all_)

    return handler


class TestParser:
    def test_stores_the_unadjusted_close_oldest_first_as_decimals(self) -> None:
        closes = _provider(_by_adjust(NVDA_NONE, NVDA_ALL)).closes(
            "NVDA", date(2024, 6, 1), date(2024, 6, 11)
        )
        assert list(closes) == [
            (date(2024, 6, 6), Decimal("1209.98001")),
            (date(2024, 6, 7), Decimal("1208.88")),
            (date(2024, 6, 10), Decimal("121.79")),
            (date(2024, 6, 11), Decimal("120.91")),
        ]
        assert all(isinstance(c, Decimal) for _d, c in closes)

    def test_factors_chain_the_split_and_dividend_adjusted_series(self) -> None:
        closes = _provider(_by_adjust(NVDA_NONE, NVDA_ALL)).closes(
            "NVDA", date(2024, 6, 1), date(2024, 6, 11)
        )
        adjusted = {
            date(2024, 6, 6): Decimal("120.46207"),
            date(2024, 6, 7): Decimal("120.35255"),
            date(2024, 6, 10): Decimal("121.25056"),
            date(2024, 6, 11): Decimal("120.38434"),
        }
        days = sorted(adjusted)
        assert set(closes.factors) == set(days[1:])  # none for the answer's first row
        for before, after in pairwise(days):
            assert closes.factors[after] == (adjusted[after] / adjusted[before]).quantize(
                providers.FACTOR_QUANT
            )
        # The split is no 90% loss: the unadjusted ratio would be 0.1.
        assert Decimal("0.99") < closes.factors[date(2024, 6, 10)] < Decimal("1.02")

    def test_rows_outside_the_window_and_unfit_closes_are_left_out(self) -> None:
        none = _body(
            ("2024-06-11", "5"), ("2024-06-10", "1e30"), ("2024-06-07", "0"), ("2024-06-01", "9")
        )
        closes = _provider(_by_adjust(none, none)).closes(
            "NVDA", date(2024, 6, 5), date(2024, 6, 11)
        )
        assert list(closes) == [(date(2024, 6, 11), Decimal("5"))]
        assert closes.dropped == 1 and closes.dropped_days == [date(2024, 6, 10)]

    def test_no_data_is_an_empty_answer_costing_one_request(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(400, text=NO_DATA)

        assert list(_provider(handler).closes("NVDA", date(2024, 6, 8), date(2024, 6, 9))) == []
        assert len(seen) == 1


class TestRequest:
    def test_two_series_end_date_exclusive_key_in_the_header(self) -> None:
        seen: list[httpx.Request] = []
        provider = _provider(_by_adjust(NVDA_NONE, NVDA_ALL, seen))
        provider.closes("BRK.b", date(2024, 6, 1), date(2024, 6, 11))
        assert [r.url.params["adjust"] for r in seen] == ["none", "all"]
        first = seen[0]
        assert first.url.host == "api.twelvedata.com" and first.url.path == "/time_series"
        assert dict(first.url.params) == {
            "symbol": "BRK.B",
            "interval": "1day",
            "start_date": "2024-06-01",
            "end_date": "2024-06-12",  # exclusive on daily rows: a day later is asked
            "adjust": "none",
            "outputsize": "5000",
        }
        assert first.headers["Authorization"] == f"apikey {TD_KEY}"
        assert all(TD_KEY not in str(r.url) for r in seen)
        assert TD_KEY not in repr(provider)

    def test_an_alias_is_sent_as_given_and_share_classes_keep_the_dot(self) -> None:
        assert TwelveDataProvider.ticker("brk.b") == "BRK.B"
        seen: list[httpx.Request] = []
        _provider(_by_adjust(NVDA_NONE, NVDA_ALL, seen)).closes(
            "VOD", date(2024, 6, 1), date(2024, 6, 11), ticker="vod.l"
        )
        assert seen[0].url.params["symbol"] == "VOD.L"

    def test_the_day_still_open_is_never_asked_for(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("purser.clock.utc_today", lambda: date(2024, 6, 11))
        seen: list[httpx.Request] = []
        provider = _provider(_by_adjust(NVDA_NONE, NVDA_ALL, seen))
        provider.closes("NVDA", date(2024, 6, 1), date(2024, 6, 11))
        assert seen[0].url.params["end_date"] == "2024-06-11"  # through the 10th
        seen.clear()
        assert list(provider.closes("NVDA", date(2024, 6, 11), date(2024, 6, 11))) == []
        assert seen == []

    def test_a_cut_off_answer_is_a_failure_not_a_gap(self) -> None:
        rows = [(f"{date(2000, 1, 1) + timedelta(days=n)}", "1") for n in range(5000)]
        with pytest.raises(PriceFetchError) as raised:
            _provider(_by_adjust(_body(*rows), _body(*rows))).closes(
                "NVDA", date(2000, 1, 1), date(2020, 1, 1)
            )
        assert raised.value.reason == "answer cut off"


class TestFailures:
    @pytest.mark.parametrize(
        ("status", "body", "expected"),
        [
            (404, '{"code":404,"message":"symbol missing","status":"error"}', (404, "not found")),
            (200, '{"code":404,"message":"symbol missing","status":"error"}', (404, "not found")),
            (401, '{"code":401,"message":"apikey incorrect","status":"error"}', (401, "refused")),
            (403, '{"code":403,"message":"plan","status":"error"}', (403, "refused")),
            (500, "oops " + TD_KEY, (500, "refused")),
            (200, "<html>" + TD_KEY, (200, "not JSON")),
            (200, '{"status":"ok"}', (200, "unexpected response")),
            (429, DAILY, (429, "daily limit reached")),
            (200, DAILY, (429, "daily limit reached")),
        ],
    )
    def test_each_failure_names_the_symbol_status_and_a_fixed_reason(
        self, status: int, body: str, expected: tuple[int, str]
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, text=body)

        with pytest.raises(PriceFetchError) as raised:
            _provider(handler).closes("ACME", date(2024, 6, 1), date(2024, 6, 11))
        assert (raised.value.symbol, raised.value.status, raised.value.reason) == (
            "ACME",
            *expected,
        )
        assert TD_KEY not in str(raised.value)

    def test_the_minute_limit_waits_into_the_next_clock_minute_and_asks_again(self) -> None:
        calls = iter([MINUTE, MINUTE])
        clock = Clock()

        def handler(request: httpx.Request) -> httpx.Response:
            body = next(calls, None)
            if body is not None:
                return httpx.Response(429, text=body)
            return httpx.Response(200, text=_body(("2024-06-10", "5")))

        closes = _provider(handler, clock).closes("ACME", date(2024, 6, 10), date(2024, 6, 10))
        assert list(closes) == [(date(2024, 6, 10), Decimal("5"))]
        assert clock.pauses[-2:] == [21.0, 60.0]  # 1000 s is 40 s into a minute, then 1 s

    def test_a_minute_limit_that_persists_fails_that_window_only(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(429, text=MINUTE)

        provider = _provider(handler)
        with pytest.raises(PriceFetchError) as raised:
            provider.closes("ACME", date(2024, 6, 10), date(2024, 6, 10))
        assert (raised.value.status, raised.value.reason) == (429, "rate limited")
        assert len(seen) == 1 + TwelveDataProvider.MINUTE_RETRIES
        with pytest.raises(PriceFetchError) as again:
            provider.closes("OTHR", date(2024, 6, 10), date(2024, 6, 10))
        assert (again.value.symbol, again.value.reason) == ("OTHR", "rate limited")
        assert len(seen) == 2 * (1 + TwelveDataProvider.MINUTE_RETRIES)  # still asked

    def test_after_the_daily_limit_nothing_more_is_asked(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(429, text=DAILY)

        provider = _provider(handler)
        for symbol in ("AAA", "BBB", "CCC"):
            with pytest.raises(PriceFetchError) as raised:
                provider.closes(symbol, date(2024, 6, 10), date(2024, 6, 10))
            assert raised.value.reason == "daily limit reached" and raised.value.symbol == symbol
        assert len(seen) == 1

    def test_a_transport_failure_names_only_its_class(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"cannot reach {request.url}")

        with pytest.raises(PriceFetchError) as raised:
            _provider(handler).closes("ACME", date(2024, 6, 10), date(2024, 6, 10))
        assert str(raised.value) == "ACME: price fetch failed (ConnectError)"
        assert raised.value.__cause__ is None


class TestPacing:
    def test_no_more_than_six_requests_in_any_minute(self) -> None:
        clock = Clock()
        stamps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            stamps.append(clock.now)
            return httpx.Response(400, text=NO_DATA)  # one request per call

        provider = _provider(handler, clock)
        for _ in range(20):
            provider.closes("ACME", date(2024, 6, 8), date(2024, 6, 9))
        assert len(stamps) == 20
        for i, stamp in enumerate(stamps):
            assert sum(1 for s in stamps[: i + 1] if stamp - s < 60) <= 6
        assert len(clock.pauses) == 3  # after the 6th, 12th and 18th


class TestWindows:
    def test_a_window_is_cut_into_its_newest_month_and_its_history_in_spans(self) -> None:
        end = date(2026, 12, 20)
        recent = end - timedelta(days=TwelveDataProvider.RECENT_DAYS)
        windows = prices._twelvedata_windows([(date(1990, 1, 1), end), (date(2026, 12, 1), end)])
        assert windows[0] == (recent, end)
        history = windows[1:-1]
        assert history[0][1] == recent - timedelta(days=1)
        assert history[-1][0] == date(1990, 1, 1)
        assert all((b - a).days + 1 <= TwelveDataProvider.SPAN_DAYS for a, b in history)
        assert all(
            later[1] == earlier[0] - timedelta(days=1) for earlier, later in pairwise(history)
        )
        assert windows[-1] == (date(2026, 12, 1), end)  # a short window is not cut

    def test_every_symbols_newest_window_goes_before_any_history(self) -> None:
        provider = providers.TwelveDataProvider("k")
        other = providers.EodhdProvider("k")
        w = [(date(2026, 12, 1), date(2026, 12, 20)), (date(2026, 1, 1), date(2026, 1, 31))]
        plans: list[prices._Plan] = [
            ("AAA", w, provider, None, [], []),
            ("BBB", w[:1], provider, None, [], []),
            ("CCC", w, other, None, [], []),
        ]
        ordered = prices._newest_first(plans)
        assert [(p[0], p[1]) for p in ordered] == [
            ("AAA", w[:1]),
            ("BBB", w[:1]),
            ("CCC", w),
            ("AAA", w[1:]),
        ]


def _symbol() -> str:
    return f"T{uuid.uuid4().hex[:6].upper()}"


def _configure(admin_client: TestClient) -> None:
    resp = admin_client.put(
        "/config", json={"price_provider": "twelvedata", "price_api_key": TD_KEY}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["price_api_key_set"] is True and TD_KEY not in resp.text


def _close_on(day: date) -> Decimal:
    return Decimal(100 + day.toordinal() % 7)


def _server(
    seen: list[tuple[str, str, date, date]],
    *,
    daily_after: int | None = None,
    weekdays: bool = False,
) -> Callable[[httpx.Request], httpx.Response]:
    """Answers any window: close 100 + weekday-ish; the adjusted series is 2%
    lower before the ex-date 20 days ago, so a dividend sits in the chain.
    ``weekdays``: no rows for weekends, so a long span stays under the
    provider's row cap as a real one does."""
    ex = today() - timedelta(days=20)

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.params
        start = date.fromisoformat(p["start_date"])
        end = date.fromisoformat(p["end_date"]) - timedelta(days=1)
        seen.append((p["symbol"], p["adjust"], start, end))
        if daily_after is not None and len(seen) > daily_after:
            return httpx.Response(429, text=DAILY)
        rows = []
        for n in range((end - start).days, -1, -1):
            day = start + timedelta(days=n)
            if weekdays and day.weekday() >= 5:
                continue
            close = _close_on(day)
            if p["adjust"] == "all" and day < ex:
                close = (close * Decimal("0.98")).quantize(Decimal("0.00001"))
            rows.append((day.isoformat(), str(close)))
        return httpx.Response(200, text=_body(*rows))

    return handler


def _factors(symbol: str) -> dict[date, Decimal | None]:
    with db.get_sessionmaker()() as session:
        return {
            d: f
            for d, f in session.execute(
                text(
                    "SELECT price_date, total_return_factor FROM security_prices"
                    " WHERE symbol = :s AND source = 'twelvedata'"
                ),
                {"s": symbol},
            )
        }


class TestRun:
    def test_a_first_backfill_stores_unadjusted_closes_with_every_factor(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _configure(admin_client)
        symbol = _symbol()
        _hold(broker, symbol, "2", days_ago=60)
        seen: list[tuple[str, str, date, date]] = []
        result = prices.run_fetch(today=today(), client=_client(_server(seen)))
        assert result.failed == [] and result.fetched > 0

        stored = _stored(symbol)
        assert {s for _d, _c, s in stored} == {"twelvedata"}
        assert all(c == _close_on(d) for d, c, _s in stored)  # unadjusted, not the 2% lower
        days = [d for d, _c, _s in stored]
        assert days == sorted(set(days)) and days[-1] <= today()

        factors = _factors(symbol)
        ex = today() - timedelta(days=20)
        # The newest month and its history were asked as two answers; the
        # day where they meet still has its factor (the older answer reaches
        # a week into the newer one), and only the very first day has none.
        assert [d for d, f in factors.items() if f is None] == [days[0]]
        before = _close_on(ex - timedelta(days=1)) * Decimal("0.98")
        assert factors[ex] == (_close_on(ex) / before).quantize(providers.FACTOR_QUANT)

        # Two series per window; every symbol's newest window before any history.
        assert {adj for _s, adj, _a, _b in seen} == {"none", "all"}
        recent_start = today() - timedelta(days=TwelveDataProvider.RECENT_DAYS + 1)
        assert seen[0][2] >= recent_start and seen[2][2] < recent_start

        again: list[tuple[str, str, date, date]] = []
        prices.run_fetch(today=today(), client=_client(_server(again)))
        assert all(start > today() - timedelta(days=10) for _s, _a, start, _e in again)

    @pytest.mark.parametrize("limits", [(), (8,), (8, 5), (7, 3, 9), (6, 4, 4, 4)])
    def test_no_window_after_a_symbols_first_day_lacks_a_factor(
        self,
        broker: str,
        admin_client: TestClient,
        limits: tuple[int, ...],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A held span of about five years and a benchmark's of over thirty
        (two history spans), filled by runs the daily limit cuts short: every
        window after a symbol's first stored day overlaps an answered one,
        in the run that asks it or a later one, so only that first day has
        no factor."""
        monkeypatch.setattr(TwelveDataProvider, "CALLS_PER_MINUTE", 10**6)  # no real pacing
        _configure(admin_client)
        held, other, bench = _symbol(), _symbol(), _symbol()
        _hold(broker, held, "1", days_ago=1800)
        _hold(broker, other, "1", days_ago=1800)
        _hold(broker, bench, "1", days_ago=12000)
        for limit in limits:
            prices.run_fetch(
                today=today(),
                client=_client(_server([], daily_after=limit, weekdays=True)),
            )
        result = prices.run_fetch(today=today(), client=_client(_server([], weekdays=True)))
        assert result.failed == []
        for symbol in (held, other, bench):
            factors = _factors(symbol)
            assert len(factors) > 1000
            assert [d for d, f in sorted(factors.items()) if f is None] == [min(factors)], symbol

    def test_recent_closes_of_every_symbol_come_before_any_history(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _configure(admin_client)
        names = sorted([_symbol(), _symbol(), _symbol()])
        for name in names:
            _hold(broker, name, "1", days_ago=90)
        seen: list[tuple[str, str, date, date]] = []
        prices.run_fetch(today=today(), client=_client(_server(seen)))
        asked = [(s, a, b) for s, _adj, a, b in seen if s in names]
        line = today() - timedelta(days=TwelveDataProvider.RECENT_DAYS + 1)
        newest = [i for i, (_s, a, _b) in enumerate(asked) if a >= line]
        history = [i for i, (_s, a, _b) in enumerate(asked) if a < line]
        assert newest and history and max(newest) < min(history)

    def test_the_daily_limit_stops_the_run_and_the_next_run_finishes(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _configure(admin_client)
        names = sorted([_symbol(), _symbol(), _symbol()])
        for name in names:
            _hold(broker, name, "1", days_ago=3)
        seen: list[tuple[str, str, date, date]] = []
        # Two requests (one symbol's window) fit under the limit.
        result = prices.run_fetch(today=today(), client=_client(_server(seen, daily_after=2)))
        assert len(seen) == 3  # the third request hit the limit; no request after it
        assert [f["status"] for f in result.failed] == [429, 429]
        assert {f["reason"] for f in result.failed} == {"daily limit reached"}
        done = [n for n in names if _stored(n)]
        assert len(done) == 1

        again: list[tuple[str, str, date, date]] = []
        second = prices.run_fetch(today=today(), client=_client(_server(again)))
        assert second.failed == []
        # The finished symbol is asked only for its last unsettled days.
        assert {s for s, *_ in again} == set(names)
        assert all(a > today() - timedelta(days=10) for s, _adj, a, _b in again if s in done)
        assert any(a < today() - timedelta(days=2) for s, _adj, a, _b in again if s not in done)
        assert all(_stored(n) for n in names)

    def test_a_symbol_twelve_data_does_not_know_is_not_asked_again_once_settled(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _configure(admin_client)
        symbol = _symbol()
        _hold(broker, symbol, "1", days_ago=60)
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(404, text='{"code":404,"message":"x","status":"error"}')

        result = prices.run_fetch(today=today(), client=_client(handler))
        assert {f["status"] for f in result.failed} == {404}
        n = len(seen)
        prices.run_fetch(today=today(), client=_client(handler))
        assert len(seen) < 2 * n  # its settled history is not asked again


class TestConfig:
    def test_it_is_a_choice_for_the_provider_and_the_fallback_with_a_write_only_key(
        self, admin_client: TestClient
    ) -> None:
        _configure(admin_client)
        assert appsettings.price_key_for("twelvedata") == TD_KEY
        assert appsettings.price_key_for("tiingo") is None  # a key goes only where entered
        got = admin_client.get("/config")
        assert got.json()["values"]["price_provider"] == "twelvedata"
        assert TD_KEY not in got.text
        resp = admin_client.put(
            "/config",
            json={"price_provider": "tiingo", "price_fallback_provider": "twelvedata"},
        )
        assert resp.status_code == 200, resp.text
        assert admin_client.put("/config", json={"price_provider": "nope"}).status_code == 422

    def test_the_symbol_ticker_alias_accepts_it(self, admin_client: TestClient) -> None:
        resp = admin_client.put(
            "/prices/symbols/VOD",
            json={"skip_providers": False, "aliases": {"twelvedata": "VOD.L"}},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["aliases"] == {"twelvedata": "VOD.L"}

    def test_the_key_test_asks_it_for_its_probe_symbol(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            day = (today() - timedelta(days=3)).isoformat()
            return httpx.Response(200, text=_body((day, "5")))

        result = prices.probe_provider("twelvedata", TD_KEY, client=_client(handler))
        assert result.ok and seen[0].url.params["symbol"] == "SPY"

        def refused(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text=json.dumps({"code": 401, "message": TD_KEY}))

        bad = prices.probe_provider("twelvedata", TD_KEY, client=_client(refused))
        assert (bad.ok, bad.status, bad.reason) == (False, 401, "refused")
