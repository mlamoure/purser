"""Total-return data for performance (issue #1344, decision 345).

Each provider close stores the day's total-return factor (its adjusted close
over the previous row's in the same answer); a window that continues stored
history is asked with a week's overlap so its first close gets one; a later
answer never erases a factor; the index chains factors per step; the job
asks current valuations' symbols before performance's; feed-held tickers and
the configured benchmarks are asked. Every provider call goes through an
httpx MockTransport. Synthetic tickers and amounts; Decimal throughout.
"""

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import db
from purser.core.holdings import parse_benchmarks
from purser.holdings import prices
from purser.holdings.providers import EodhdProvider, TiingoProvider
from purser.models import Position, SecurityPrice
from tests.conftest import today
from tests.test_prices import FAKE_KEY, _client, _hold, _symbol, _tiingo
from tests.test_prices_feed import _feed

D = Decimal
Handler = Callable[[httpx.Request], httpx.Response]


def _tiingo_body(rows: list[tuple[date, str, str]]) -> str:
    """A Tiingo-shaped body: (date, close, adjClose) rows as JSON numbers."""
    body = ",".join(
        f'{{"date": "{d.isoformat()}T00:00:00.000Z", "close": {c}, "adjClose": {a}}}'
        for d, c, a in rows
    )
    return f"[{body}]"


def _series(adjusted: Callable[[date], str], *, close: str = "100") -> Handler:
    """A Tiingo-shaped provider answering every weekday in the asked window
    with ``close`` and the adjusted close ``adjusted(day)``."""

    def handler(request: httpx.Request) -> httpx.Response:
        start = date.fromisoformat(request.url.params["startDate"])
        end = date.fromisoformat(request.url.params["endDate"])
        rows = []
        day = start
        while day <= end:
            if day.weekday() < 5 and day < today():
                rows.append((day, close, adjusted(day)))
            day += timedelta(days=1)
        return httpx.Response(200, text=_tiingo_body(rows))

    return handler


def _factors(symbol: str) -> dict[date, Decimal | None]:
    with db.get_sessionmaker()() as session:
        return {
            p.price_date: p.total_return_factor
            for p in session.execute(
                select(SecurityPrice).where(SecurityPrice.symbol == symbol)
            ).scalars()
        }


def _set_benchmarks(admin_client: TestClient, symbols: list[str]) -> None:
    resp = admin_client.put("/config", json={"price_benchmarks": symbols})
    assert resp.status_code == 200, resp.text


@pytest.fixture
def broker(admin_client: TestClient) -> str:
    resp = admin_client.post(
        "/accounts", json={"name": "Broker", "type": "brokerage", "path": "assets.broker"}
    )
    account_id = resp.json()["id"]
    assert (
        admin_client.patch(
            f"/accounts/{account_id}", json={"holdings_source": "manual"}
        ).status_code
        == 200
    )
    return account_id


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


class TestParsing:
    def test_tiingo_factors_come_from_adjclose_and_the_close_stays_raw(self) -> None:
        d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
        body = _tiingo_body([(d0, "100", "50"), (d1, "102", "51"), (d2, "51", "51.51")])
        provider = TiingoProvider(
            FAKE_KEY, client=_client(lambda r: httpx.Response(200, text=body))
        )
        closes = provider.closes("ACME", d0, d2)
        assert list(closes) == [(d0, D("100")), (d1, D("102")), (d2, D("51"))]
        # The first row of an answer has no factor; a split on d2 (raw close
        # halves) leaves the adjusted ratio a plain 1%.
        assert closes.factors == {d1: D("1.02"), d2: D("1.01")}

    def test_eodhd_factors_come_from_adjusted_close(self) -> None:
        d0, d1 = date(2025, 3, 3), date(2025, 3, 4)
        # JSON numbers as the provider sends them; the parser reads Decimal.
        body = (
            f'[{{"date": "{d0}", "close": 10, "adjusted_close": 8}},'
            f'{{"date": "{d1}", "close": 10, "adjusted_close": 8.2}}]'
        )
        provider = EodhdProvider(FAKE_KEY, client=_client(lambda r: httpx.Response(200, text=body)))
        closes = provider.closes("ACME", d0, d1)
        assert closes.factors == {d1: D("1.025")}

    def test_a_row_without_an_adjusted_close_breaks_no_other(self) -> None:
        d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
        body = (
            "["
            f'{{"date": "{d0}", "close": 10, "adjClose": 10}},'
            f'{{"date": "{d1}", "close": 11}},'
            f'{{"date": "{d2}", "close": 12, "adjClose": 12}}'
            "]"
        )
        provider = TiingoProvider(
            FAKE_KEY, client=_client(lambda r: httpx.Response(200, text=body))
        )
        closes = provider.closes("ACME", d0, d2)
        assert len(closes) == 3
        # d2's factor spans the two rows that had an adjusted close.
        assert closes.factors == {d2: D("1.2")}


# ---------------------------------------------------------------------------
# Storing
# ---------------------------------------------------------------------------


class TestStoring:
    @pytest.mark.usefixtures("no_benchmarks")
    def test_a_later_answer_on_a_new_base_keeps_the_index_right(
        self, broker: str, admin_client: TestClient
    ) -> None:
        """The provider recomputes its adjusted closes after a dividend: the
        second answer's levels are on another base. Stored ratios from each
        answer still chain to the true total return across the boundary."""
        _tiingo(admin_client)
        symbol = _symbol()
        _hold(broker, symbol, "1", days_ago=30)
        start = today() - timedelta(days=37)

        def level(day: date) -> D:  # the true total-return level: +0.1% a weekday
            n = sum(
                1 for k in range((day - start).days) if (start + timedelta(days=k)).weekday() < 5
            )
            return D("1.001") ** n

        first = prices.run_fetch(
            today=today() - timedelta(days=10),
            client=_client(_series(lambda d: str(level(d) * 40))),
        )
        assert first.failed == []
        # A dividend since: the provider's whole adjusted series is rebased.
        second = prices.run_fetch(
            today=today(), client=_client(_series(lambda d: str(level(d) * 39)))
        )
        assert second.failed == []
        with db.get_sessionmaker()() as session:
            index = prices.total_return_index(
                session, symbol, today() - timedelta(days=30), today()
            )
        a, b = today() - timedelta(days=30), today() - timedelta(days=1)
        assert index(a) is not None and index(b) is not None
        got = index(b) / index(a)
        want = level(max(d for d in _weekdays(a - timedelta(days=4), b) if d <= b)) / level(
            max(d for d in _weekdays(a - timedelta(days=4), a) if d <= a)
        )
        assert abs(got - want) < D("1e-15")

    @pytest.mark.usefixtures("no_benchmarks")
    def test_a_continuing_window_is_asked_with_overlap_and_fills_its_first_factor(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _tiingo(admin_client)
        symbol = _symbol()
        _hold(broker, symbol, "1", days_ago=20)
        asked: list[str] = []
        handler = _series(lambda d: "50")

        def recording(request: httpx.Request) -> httpx.Response:
            asked.append(request.url.params["startDate"])
            return handler(request)

        prices.run_fetch(today=today() - timedelta(days=7), client=_client(recording))
        prices.run_fetch(today=today(), client=_client(recording))
        assert len(asked) == 2
        # The first call opens the history: from a week before the first day
        # held. The second continues it: a week earlier than its own window.
        assert date.fromisoformat(asked[0]) == today() - timedelta(days=27)
        assert date.fromisoformat(asked[1]) < today() - timedelta(days=7)
        factors = _factors(symbol)
        weekdays = sorted(d for d in factors if d >= today() - timedelta(days=20))
        # Every stored weekday after the first has a factor: none is lost at
        # the boundary between the two runs.
        assert all(factors[d] == D(1) for d in weekdays[1:])

    @pytest.mark.usefixtures("clean_db")
    def test_a_later_answer_never_erases_a_factor(self) -> None:
        symbol = _symbol()
        d0, d1 = date(2025, 3, 3), date(2025, 3, 4)
        with db.get_sessionmaker()() as session:
            prices._insert_closes(
                session, symbol, "tiingo", [(d0, D(10)), (d1, D(11))], {d1: D("1.1")}
            )
            # An answer whose first row is d1: no factor for it.
            again = prices._insert_closes(session, symbol, "tiingo", [(d1, D(11))], {})
            assert again == []  # nothing new inserted
            stored = session.execute(
                select(SecurityPrice.total_return_factor).where(
                    SecurityPrice.symbol == symbol, SecurityPrice.price_date == d1
                )
            ).scalar_one()
            assert stored == D("1.1")
            # A close never changes once published; a factor is filled in.
            prices._insert_closes(session, symbol, "tiingo", [(d0, D(99))], {d0: D("1.05")})
            row = session.execute(
                select(SecurityPrice).where(
                    SecurityPrice.symbol == symbol, SecurityPrice.price_date == d0
                )
            ).scalar_one()
            assert (row.close, row.total_return_factor) == (D(10), D("1.05"))
            session.rollback()


def _weekdays(a: date, b: date) -> list[date]:
    out = []
    day = a
    while day <= b:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# What the job asks, and in what order
# ---------------------------------------------------------------------------


class TestNeeds:
    def test_current_positions_are_asked_before_performance_symbols(
        self, broker: str, admin_client: TestClient
    ) -> None:
        """A provider that allows one call: the hand-tracked position's
        close is fetched, the feed-held ticker and the benchmark are not."""
        _tiingo(admin_client)
        held, feed_held = _symbol(), _symbol()
        _set_benchmarks(admin_client, [_symbol()])
        _hold(broker, held, "1", days_ago=10)
        _feed(feed_held, (5, "31.5"))
        calls: list[str] = []
        ok = _series(lambda d: "1")

        def one_call(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if len(calls) > 1:
                return httpx.Response(429, text="{}")
            return ok(request)

        # Names sort the held symbol anywhere among the three; the order is
        # by need, not by name.
        result = prices.run_fetch(today=today(), client=_client(one_call))
        assert held.lower() in calls[0]
        assert {f["symbol"] for f in result.failed} <= {feed_held} | set(appsettings_benchmarks())

    @pytest.mark.usefixtures("no_benchmarks")
    def test_a_closed_positions_history_never_starves_todays_close(
        self, broker: str, admin_client: TestClient
    ) -> None:
        """After 0127 every history is asked again: a symbol held today goes
        before one whose need is history only, whatever their names."""
        _tiingo(admin_client)
        held, sold = "ZZ" + _symbol()[:6], "AA" + _symbol()[:6]
        _hold(broker, sold, "1", days_ago=60)
        _hold(broker, sold, "0", days_ago=30)  # history only now
        _hold(broker, held, "1", days_ago=10)
        calls: list[str] = []
        ok = _series(lambda d: "1")

        def one_call(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return ok(request) if len(calls) == 1 else httpx.Response(429, text="{}")

        prices.run_fetch(today=today(), client=_client(one_call))
        assert held.lower() in calls[0]

    @pytest.mark.usefixtures("no_benchmarks")
    def test_eodhd_is_asked_for_the_last_year_first(
        self, broker: str, admin_client: TestClient
    ) -> None:
        """EODHD's free plan serves one year of history: a longer window is
        asked as its last year first, so a refusal of the older part never
        costs the symbol its recent closes."""
        from tests.test_prices_providers import _configure

        _configure(admin_client, primary="eodhd", fallback=None)
        symbol = _symbol()
        _hold(broker, symbol, "1", days_ago=500)
        asked: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            start = date.fromisoformat(request.url.params["from"])
            end = date.fromisoformat(request.url.params["to"])
            asked.append((start.isoformat(), end.isoformat()))
            if start < today() - timedelta(days=366):
                return httpx.Response(403, text="{}")  # beyond the plan's year
            day, rows = start, []
            while day <= end:
                if day.weekday() < 5 and day < today():
                    rows.append(f'{{"date": "{day}", "close": 5, "adjusted_close": 5}}')
                day += timedelta(days=1)
            return httpx.Response(200, text="[" + ",".join(rows) + "]")

        prices.run_fetch(today=today(), client=_client(handler))
        assert asked[0] == ((today() - timedelta(days=365)).isoformat(), today().isoformat())
        assert len(asked) == 2
        # The refused older part is recorded as answered: not asked daily.
        asked.clear()
        prices.run_fetch(today=today(), client=_client(handler))
        assert all(date.fromisoformat(a) >= today() - timedelta(days=366) for a, _b in asked)
        stored = {d for d, _f in _factors(symbol).items()}
        assert max(stored) >= today() - timedelta(days=4)

    def test_the_benchmark_is_asked_from_the_first_investment_value(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _tiingo(admin_client)
        bench = _symbol()
        _set_benchmarks(admin_client, [bench])
        _hold(broker, _symbol(), "1", days_ago=40)
        windows: dict[str, tuple[str, str]] = {}
        ok = _series(lambda d: "1")

        def handler(request: httpx.Request) -> httpx.Response:
            name = request.url.path.split("/")[3]
            windows[name] = (request.url.params["startDate"], request.url.params["endDate"])
            return ok(request)

        prices.run_fetch(today=today(), client=_client(handler))
        start, end = windows[bench.lower()]
        assert date.fromisoformat(start) <= today() - timedelta(days=47)
        assert date.fromisoformat(end) == today()

    def test_no_benchmark_is_asked_without_a_provider(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _set_benchmarks(admin_client, [_symbol()])
        _hold(broker, _symbol(), "1", days_ago=5)
        with db.get_sessionmaker()() as session:
            assert prices.benchmark_needs(session, today=today()) == {}


def appsettings_benchmarks() -> list[str]:
    from purser import appsettings

    appsettings.invalidate()
    return list(appsettings.effective().price_benchmarks)


# ---------------------------------------------------------------------------
# The index and the benchmark setting
# ---------------------------------------------------------------------------


class TestJunctions:
    @pytest.mark.usefixtures("no_benchmarks")
    def test_history_extended_backwards_chains_through_the_junction(
        self, broker: str, admin_client: TestClient
    ) -> None:
        """A backdated event asks for days before the stored closes: the
        call runs a week into them, so their first close gets its factor and
        a year's index reads through the junction."""
        from purser.holdings import service

        _tiingo(admin_client)
        symbol = _symbol()
        _hold(broker, symbol, "1", days_ago=10)
        handler = _series(lambda d: str(D(100) + D((d - date(2020, 1, 1)).days) / 100))
        prices.run_fetch(today=today(), client=_client(handler))
        with db.get_sessionmaker()() as session:
            position = session.execute(
                select(Position).where(Position.symbol == symbol)
            ).scalar_one()
            service.record_event(
                session,
                position_id=position.id,
                kind="buy",
                occurred_on=today() - timedelta(days=200),
                quantity=D(1),
                token=None,
            )
            session.commit()
        asked: list[tuple[str, str]] = []

        def recording(request: httpx.Request) -> httpx.Response:
            asked.append((request.url.params["startDate"], request.url.params["endDate"]))
            return handler(request)

        prices.run_fetch(today=today(), client=_client(recording))
        (_start, end) = asked[0]
        assert date.fromisoformat(end) >= today() - timedelta(days=17)  # into the stored range
        with db.get_sessionmaker()() as session:
            index = prices.total_return_index(
                session, symbol, today() - timedelta(days=190), today()
            )
        assert index.broken_at == []
        a, b = today() - timedelta(days=190), today() - timedelta(days=1)
        assert index.within(a, b)(b) is not None

    @pytest.mark.usefixtures("no_benchmarks")
    def test_a_gap_between_held_spans_breaks_only_figures_across_it(
        self, broker: str, admin_client: TestClient
    ) -> None:
        _tiingo(admin_client)
        symbol = _symbol()
        from tests.test_prices import _close_position

        # Sold and closed, then bought again: two positions, two held spans.
        _hold(broker, symbol, "1", days_ago=120)
        _hold(broker, symbol, "0", days_ago=100)
        _close_position(symbol)
        _hold(broker, symbol, "1", days_ago=20)
        prices.run_fetch(today=today(), client=_client(_series(lambda d: "7")))
        with db.get_sessionmaker()() as session:
            index = prices.total_return_index(
                session, symbol, today() - timedelta(days=120), today()
            )
        assert len(index.broken_at) == 1
        early, late = today() - timedelta(days=110), today() - timedelta(days=2)
        assert index.within(early, late)(late) is None
        assert index.within(today() - timedelta(days=15), late)(late) is not None

    @pytest.mark.usefixtures("no_benchmarks")
    def test_an_overlap_corrects_a_stored_factor(
        self, broker: str, admin_client: TestClient
    ) -> None:
        """A dividend the provider applied late shows in the next answer's
        overlap rows: their factors replace the stored ones."""
        _tiingo(admin_client)
        symbol = _symbol()
        _hold(broker, symbol, "1", days_ago=20)
        prices.run_fetch(today=today() - timedelta(days=3), client=_client(_series(lambda d: "50")))
        before = _factors(symbol)
        # The provider now says the stored days returned 0.5% more one day.
        bump = max(d for d in before if d < today() - timedelta(days=5) and before[d])

        def late(d: date) -> str:
            return "50.25" if d >= bump else "50"

        prices.run_fetch(today=today(), client=_client(_series(late)))
        assert _factors(symbol)[bump] == D("1.005")


class TestIndex:
    @pytest.mark.usefixtures("clean_db")
    def test_no_provider_reads_no_index(self) -> None:
        with db.get_sessionmaker()() as session:
            index = prices.total_return_index(
                session, _symbol(), today() - timedelta(days=9), today()
            )
        assert index(today()) is None

    def test_a_manual_close_is_never_chained(self, admin_client: TestClient) -> None:
        _tiingo(admin_client)
        symbol = _symbol()
        with db.get_sessionmaker()() as session:
            for n in range(5):
                session.add(
                    SecurityPrice(
                        symbol=symbol,
                        price_date=today() - timedelta(days=n),
                        source="manual",
                        close=D(10 + n),
                    )
                )
            session.commit()
            index = prices.total_return_index(session, symbol, today() - timedelta(days=4), today())
        assert index(today()) is None


@pytest.mark.parametrize(
    ("symbol", "aliases", "expected"),
    [
        ("SPY", None, False),
        ("GSPC.INDX", None, True),
        ("SP500", {"eodhd": "GSPC.INDX"}, True),
    ],
)
def test_an_index_is_price_only(
    symbol: str, aliases: dict[str, str] | None, expected: bool
) -> None:
    assert prices.price_only(symbol, aliases) is expected


class TestBenchmarkSetting:
    def test_spy_is_the_default_and_the_list_is_normalized(self, admin_client: TestClient) -> None:
        assert admin_client.get("/config").json()["values"]["price_benchmarks"] == ["SPY"]
        _set_benchmarks(admin_client, [" vti", "SPY", "vti"])
        assert admin_client.get("/config").json()["values"]["price_benchmarks"] == ["VTI", "SPY"]

    def test_more_than_five_is_refused(self, admin_client: TestClient) -> None:
        resp = admin_client.put(
            "/config", json={"price_benchmarks": ["A", "B", "C", "D", "E", "F"]}
        )
        assert resp.status_code == 422

    def test_status_lists_the_benchmarks(self, admin_client: TestClient) -> None:
        _set_benchmarks(admin_client, ["SPY", "GSPC.INDX"])
        body = admin_client.get("/prices/status").json()
        assert [(b["symbol"], b["price_only"]) for b in body["benchmarks"]] == [
            ("SPY", False),
            ("GSPC.INDX", True),
        ]

    def test_the_env_parser(self) -> None:
        assert parse_benchmarks("spy, vt ,") == ("SPY", "VT")
        assert parse_benchmarks("") == ()
