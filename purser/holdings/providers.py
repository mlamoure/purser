"""Price providers (decision 89). A provider sees ticker symbols only — never
quantities, accounts or values — and answers daily closes.

Ships with what is implemented: ``tiingo``, ``eodhd`` and ``twelvedata`` for
securities (#686, decision 139), and ``coinbase`` for crypto symbols (#1211, decision
239): a symbol's type (``security_settings.kind``) decides which kind of
provider is ever asked for it. Each takes a per-call ``ticker``: the
symbol's alias for it (``security_settings``), else its own spelling of the
Purser symbol (``ticker()``; Coinbase's is the symbol's USD pair,
``coinbase_pair``). Another provider is a class here
plus a wider ``security_prices.source`` CHECK and a wider
``price_answered.source`` CHECK: the job stores a provider's closes and
the date ranges it answered for good in one savepoint, so a provider missing
from either stores nothing for that window (the window fails, the others go
on).

Secrets: the API key travels only in the request's Authorization header. It
is never logged, never part of an exception message, and never chained into a
traceback (httpx errors are re-raised ``from None`` as a ``PriceFetchError``
carrying the symbol and status code).
"""

import json
import re
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from itertools import pairwise
from typing import Protocol
from urllib.parse import quote

import httpx

from purser.core import holdings as core

TIINGO = "tiingo"
EODHD = "eodhd"
TWELVEDATA = "twelvedata"
PROVIDERS = (TIINGO, EODHD, TWELVEDATA)  # the securities providers
COINBASE = "coinbase"
CRYPTO_PROVIDERS = (COINBASE,)
SECURITY = "security"
CRYPTO = "crypto"
KINDS = (SECURITY, CRYPTO)  # security_settings.kind
# The quote currency of every crypto pair this version prices (decision 239).
CRYPTO_QUOTE = "USD"
_PAIR = re.compile(r"^[A-Z0-9]{1,15}(-[A-Z0-9]{1,15})?$")


class PriceFetchError(Exception):
    """One symbol's fetch failed. The message names the symbol and the HTTP
    status (or the transport failure's class name) and nothing else."""

    def __init__(self, symbol: str, status: int | None, reason: str) -> None:
        detail = f"HTTP {status}" if status is not None else reason
        super().__init__(f"{symbol}: price fetch failed ({detail})")
        self.symbol = symbol
        self.status = status
        self.reason = reason


# ``security_prices.total_return_factor`` is NUMERIC(30,20) (#1344, decision
# 345): ten integer digits, twenty places.
FACTOR_QUANT = Decimal("1e-20")
MAX_FACTOR = Decimal("1e10")


class Closes(list[tuple[date, Decimal]]):
    """A provider's closes for one window. ``dropped`` counts the rows it left
    out because their close does not fit a price (NUMERIC(24,10)): one absurd
    row costs that row, never the window (decision 89).

    ``factors`` (#1344, decision 345): per date, the day's total return as
    the provider states it, its adjusted close over its adjusted close on the
    previous row of the SAME answer. Two adjusted closes of one answer share
    one base, so the ratio stays right after the provider recomputes its
    adjusted series for a later dividend or split; an adjusted close stored
    on its own would not. The first row of an answer has none."""

    def __init__(self, rows: list[tuple[date, Decimal]] | None = None, dropped: int = 0) -> None:
        super().__init__(rows or [])
        self.dropped = dropped
        self.factors: dict[date, Decimal] = {}
        # The dates of the rows ``dropped`` counts, so a caller keeping part
        # of an answer counts only its own (#1344).
        self.dropped_days: list[date] = []
        # Factors of an answer's rows outside the window it was asked for
        # (the overlap, #1344), set on closes already stored.
        self.outside_factors: dict[date, Decimal] = {}


def factor(before: Decimal, after: Decimal) -> Decimal | None:
    """``after / before`` as a stored factor, or None when either is not
    positive or the ratio does not fit the column."""
    if before <= 0 or after <= 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 60
        value = (after / before).quantize(FACTOR_QUANT)
    return value if value < MAX_FACTOR else None


def chain_factors(levels: list[tuple[date, Decimal]]) -> dict[date, Decimal]:
    """Per date after the first, the ratio of its level to the previous
    date's (the levels sorted by date)."""
    out: dict[date, Decimal] = {}
    ordered = sorted(levels)
    for (_d0, a), (d1, b) in pairwise(ordered):
        ratio = factor(a, b)
        if ratio is not None:
            out[d1] = ratio
    return out


class PriceProvider(Protocol):
    name: str
    # A widely held symbol the provider is sure to price, asked for a few
    # recent closes to test a key (``prices.probe_provider``, #682).
    probe_symbol: str

    def closes(
        self, symbol: str, start: date, end: date, *, ticker: str | None = None
    ) -> list[tuple[date, Decimal]]:
        """Daily closes of ``symbol`` from ``start`` to ``end`` inclusive
        (a ``Closes`` when the provider drops rows), asked as ``ticker`` when
        given (an alias), else as the provider spells ``symbol``. Failures
        name ``symbol``, Purser's own."""
        ...


def _close(raw: Decimal | int) -> Decimal | None:
    """A close as Purser stores it (NUMERIC(24,10)), or None when it does not
    fit one. Quantized first, in a local decimal context, and checked after:
    a value just under the limit can round up to it."""
    try:
        with localcontext() as ctx:
            ctx.prec = 60
            value = Decimal(raw)
            if not value.is_finite():
                return None
            value = value.quantize(core.PRICE_QUANT)
    except (InvalidOperation, ArithmeticError):
        return None
    return value if abs(value) < core.MAX_PRICE else None


def _rows(symbol: str, status: int, text: str, start: date, end: date, *, adjusted: str) -> Closes:
    """A JSON array of ``{date, close, ...}`` rows as closes in [start, end]:
    floats never touch a price (``parse_float=Decimal``, guardrail 1); a row
    whose close does not fit a price is dropped and counted; a non-positive
    or malformed row is skipped. The provider's split- and
    dividend-adjusted close (field ``adjusted``) gives each kept row after
    the first its ``factors`` entry (``chain_factors``); the close stored is
    always the unadjusted one."""
    try:
        body = json.loads(text, parse_float=Decimal)
    except ValueError:
        raise PriceFetchError(symbol, status, "not JSON") from None
    if not isinstance(body, list):
        raise PriceFetchError(symbol, status, "unexpected response")
    out = Closes()
    levels: list[tuple[date, Decimal]] = []
    for row in body:
        if not isinstance(row, dict):
            continue
        raw_date, raw_close = row.get("date"), row.get("close")
        if not isinstance(raw_date, str):
            continue
        if isinstance(raw_close, bool) or not isinstance(raw_close, Decimal | int):
            continue
        try:
            day = date.fromisoformat(raw_date[:10])
        except ValueError:
            continue
        if not start <= day <= end:
            continue
        close = _close(raw_close)
        if close is None:
            out.dropped += 1  # out of range: this row only
            out.dropped_days.append(day)
            continue
        if close <= 0:
            continue
        out.append((day, close))
        raw_adjusted = row.get(adjusted)
        if not isinstance(raw_adjusted, bool) and isinstance(raw_adjusted, Decimal | int):
            levels.append((day, Decimal(raw_adjusted)))
    out.factors = chain_factors(levels)
    return out


class TiingoProvider:
    """Tiingo end-of-day prices: ``GET /tiingo/daily/{ticker}/prices``.

    Stores the UNADJUSTED ``close``: a quantity recorded before a split times
    the close of that day is that day's value, which an adjusted series would
    misstate. ``adjClose`` (split and dividend adjusted, CRSP method) gives
    each day's total-return factor (#1344). Parses the body with
    ``json.loads(..., parse_float=Decimal)``: a float never touches a price
    (guardrail 1)."""

    name = TIINGO
    probe_symbol = "SPY"
    base_url = "https://api.tiingo.com/tiingo/daily"
    TIMEOUT = 20.0  # seconds, per request (also the price job's shared client)

    def __init__(
        self, api_key: str, *, client: httpx.Client | None = None, timeout: float = TIMEOUT
    ) -> None:
        self._key = api_key
        self._client = client
        self._timeout = timeout

    def __repr__(self) -> str:  # never the key
        return "TiingoProvider()"

    @staticmethod
    def ticker(symbol: str) -> str:
        """Tiingo spells share classes with a dash (BRK-B), Purser may store
        BRK.B."""
        return symbol.replace(".", "-").lower()

    def closes(self, symbol: str, start: date, end: date, *, ticker: str | None = None) -> Closes:
        from purser import inert

        inert.refuse()  # a copy started inert calls out to no one (decision 200)
        name = (ticker or self.ticker(symbol)).lower()
        url = f"{self.base_url}/{quote(name, safe='-.')}/prices"
        params = {"startDate": start.isoformat(), "endDate": end.isoformat()}
        headers = {"Authorization": f"Token {self._key}", "Accept": "application/json"}
        try:
            if self._client is not None:
                resp = self._client.get(url, params=params, headers=headers)
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    resp = client.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise PriceFetchError(symbol, None, type(exc).__name__) from None
        if resp.status_code == 404:
            raise PriceFetchError(symbol, 404, "not found")
        if resp.status_code != 200:
            raise PriceFetchError(symbol, resp.status_code, "refused")
        return _rows(symbol, resp.status_code, resp.text, start, end, adjusted="adjClose")


class EodhdProvider:
    """EODHD end-of-day prices (#686, decision 139):
    ``GET /api/eod/{TICKER}.{EXCHANGE}?from&to&fmt=json``.

    Stores the UNADJUSTED ``close`` ("as traded"), for the reason
    ``TiingoProvider`` does; ``adjusted_close`` (splits and dividends) gives
    each day's total-return factor (#1344). The key travels only
    in the Authorization header (EODHD accepts ``Bearer``). Covers non-US
    listings and US mutual funds; the free plan allows 20 calls a day, so a
    402 (the daily limit) is reported as such and the window retried on the
    next run."""

    name = EODHD
    probe_symbol = "AAPL"
    base_url = "https://eodhd.com/api/eod"
    TIMEOUT = 20.0

    def __init__(
        self, api_key: str, *, client: httpx.Client | None = None, timeout: float = TIMEOUT
    ) -> None:
        self._key = api_key
        self._client = client
        self._timeout = timeout

    def __repr__(self) -> str:  # never the key
        return "EodhdProvider()"

    @staticmethod
    def ticker(symbol: str) -> str:
        """EODHD's spelling of a Purser symbol: TICKER.EXCHANGE, US listings
        as ``.US``. A one-letter suffix is a share class (BRK.B -> BRK-B.US);
        a longer one is taken as the exchange already (VOD.LSE, SHOP.TO).
        Anything else is an alias (``security_settings``)."""
        base, dot, suffix = symbol.upper().rpartition(".")
        if not dot:
            return f"{suffix}.US"
        if len(suffix) == 1:
            return f"{base}-{suffix}.US"
        return f"{base}.{suffix}"

    def closes(self, symbol: str, start: date, end: date, *, ticker: str | None = None) -> Closes:
        from purser import inert

        inert.refuse()  # a copy started inert calls out to no one (decision 200)
        name = (ticker or self.ticker(symbol)).upper()
        url = f"{self.base_url}/{quote(name, safe='-.')}"
        params = {"from": start.isoformat(), "to": end.isoformat(), "fmt": "json", "order": "a"}
        headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
        try:
            if self._client is not None:
                resp = self._client.get(url, params=params, headers=headers)
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    resp = client.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise PriceFetchError(symbol, None, type(exc).__name__) from None
        if resp.status_code == 404:
            raise PriceFetchError(symbol, 404, "not found")
        if resp.status_code == 402:
            raise PriceFetchError(symbol, 402, "daily limit reached")
        if resp.status_code == 429:
            raise PriceFetchError(symbol, 429, "rate limited")
        if resp.status_code != 200:
            raise PriceFetchError(symbol, resp.status_code, "refused")
        return _rows(symbol, resp.status_code, resp.text, start, end, adjusted="adjusted_close")


def _td_failure(symbol: str, code: int, message: str) -> PriceFetchError | None:
    """A Twelve Data error as a fetch failure, or None when it only says the
    window holds no rows. ``code`` is the HTTP status or the body's own
    ``code``; ``message`` is read to tell the daily credit limit from the
    per-minute one and is never kept."""
    text = message.lower()
    if code == 429:
        reason = "daily limit reached" if "for the day" in text else "rate limited"
        return PriceFetchError(symbol, 429, reason)
    if code == 404:
        return PriceFetchError(symbol, 404, "not found")
    if code == 400 and "no data is available" in text:
        return None
    return PriceFetchError(symbol, code, "refused")


def _td_level(raw: object) -> Decimal | None:
    """A Twelve Data price (a JSON string, or a number) as a Decimal."""
    if isinstance(raw, bool) or not isinstance(raw, str | int | Decimal):
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def _td_by_day(rows: list[object]) -> dict[date, Decimal]:
    out: dict[date, Decimal] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("datetime"), str):
            continue
        try:
            day = date.fromisoformat(row["datetime"][:10])
        except ValueError:
            continue
        level = _td_level(row.get("close"))
        if level is not None:
            out[day] = level
    return out


def _td_closes(raw: list[object], adjusted: list[object], start: date, end: date) -> Closes:
    """Closes in [start, end] from the unadjusted series (the close stored),
    with ``factors`` chained from the split- and dividend-adjusted series of
    the same window (``chain_factors``), as ``_rows`` does for the other
    providers."""
    levels = _td_by_day(adjusted)
    out = Closes()
    chain: list[tuple[date, Decimal]] = []
    for day, value in sorted(_td_by_day(raw).items()):
        if not start <= day <= end:
            continue
        close = _close(value)
        if close is None:
            out.dropped += 1  # out of range: this row only
            out.dropped_days.append(day)
            continue
        if close <= 0:
            continue
        out.append((day, close))
        if day in levels:
            chain.append((day, levels[day]))
    out.factors = chain_factors(chain)
    return out


class TwelveDataProvider:
    """Twelve Data end-of-day prices:
    ``GET /time_series?symbol&interval=1day&start_date&end_date&adjust``.

    Prices arrive as JSON strings, newest first. Its default series is split
    adjusted, so two series are asked for each window (two credits): the
    UNADJUSTED ``adjust=none`` closes are stored, for the reason
    ``TiingoProvider`` states, and ``adjust=all`` (splits and dividends)
    gives each day's total-return factor. ``end_date`` is exclusive for
    daily rows, so a day later is asked. The key travels only in the
    Authorization header.

    The free plan allows 8 credits a minute and 800 a day: calls are paced
    under the minute limit, leaving room for other users of the key (a
    refusal waits for the next clock minute and tries again, up to
    ``MINUTE_RETRIES`` times; a minute limit that outlasts them fails that
    window only); the daily limit is reported once and every later call of
    this instance fails the same way without asking, so the run stores what
    it has and the windows not answered are asked again on the next run. The
    day still open (today's UTC date) is never asked for: its bar is not a
    close yet."""

    name = TWELVEDATA
    probe_symbol = "SPY"
    base_url = "https://api.twelvedata.com/time_series"
    TIMEOUT = 20.0
    CALLS_PER_MINUTE = 6  # of the free plan's 8: the key may have other callers
    MINUTE_RETRIES = 3
    MAX_ROWS = 5000  # a request's rows; a longer window is asked in spans
    RECENT_DAYS = 31  # the newest part of a window, asked before its history
    SPAN_DAYS = 6500  # about 4,650 trading days, under MAX_ROWS

    def __init__(
        self,
        api_key: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = TIMEOUT,
        pause: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self._key = api_key
        self._wall = wall
        self._client = client
        self._timeout = timeout
        self._pause = pause
        self._now = now
        self._calls: deque[float] = deque()
        self._refused: PriceFetchError | None = None  # the limit that ended this run's asking

    def __repr__(self) -> str:  # never the key
        return "TwelveDataProvider()"

    @staticmethod
    def ticker(symbol: str) -> str:
        """Twelve Data spells a share class with a dot (BRK.B), as Purser."""
        return symbol.upper()

    def _pace(self) -> None:
        while True:
            now = self._now()
            while self._calls and now - self._calls[0] >= 60:
                self._calls.popleft()
            if len(self._calls) < self.CALLS_PER_MINUTE:
                self._calls.append(now)
                return
            self._pause(60 - (now - self._calls[0]) + 0.1)

    def _series(self, symbol: str, name: str, start: date, end: date, adjust: str) -> list[object]:
        """One series' ``values`` rows, [] when the window holds none."""
        params = {
            "symbol": name,
            "interval": "1day",
            "start_date": start.isoformat(),
            "end_date": (end + timedelta(days=1)).isoformat(),
            "adjust": adjust,
            "outputsize": str(self.MAX_ROWS),
        }
        headers = {"Authorization": f"apikey {self._key}", "Accept": "application/json"}
        for attempt in range(1 + self.MINUTE_RETRIES):
            if self._refused is not None:
                raise PriceFetchError(symbol, 429, self._refused.reason)
            self._pace()
            try:
                if self._client is not None:
                    resp = self._client.get(self.base_url, params=params, headers=headers)
                else:
                    with httpx.Client(timeout=self._timeout) as client:
                        resp = client.get(self.base_url, params=params, headers=headers)
            except httpx.HTTPError as exc:
                raise PriceFetchError(symbol, None, type(exc).__name__) from None
            try:
                body = json.loads(resp.text, parse_float=Decimal)
            except ValueError:
                body = None
            code = resp.status_code
            message = ""
            if isinstance(body, dict):
                if isinstance(body.get("message"), str):
                    message = body["message"]
                if (
                    code == 200
                    and body.get("status") == "error"
                    and isinstance(body.get("code"), int)
                ):
                    code = body["code"]  # an error the body reports under a 200
            if code != 200:
                failure = _td_failure(symbol, code, message)
                if failure is None:
                    return []
                if failure.reason == "rate limited":
                    if attempt < self.MINUTE_RETRIES:
                        # The minute's credits are spent: Twelve Data counts by
                        # clock minute, so wait into the next one.
                        self._pause(61 - self._wall() % 60)
                        continue
                    raise failure  # this window only; the run goes on
                # The daily limit: nothing more is asked of this instance.
                if failure.status == 429:
                    self._refused = failure
                raise failure
            if not isinstance(body, dict):
                raise PriceFetchError(symbol, 200, "not JSON")
            rows = body.get("values")
            if not isinstance(rows, list):
                raise PriceFetchError(symbol, 200, "unexpected response")
            if len(rows) >= self.MAX_ROWS:
                raise PriceFetchError(symbol, 200, "answer cut off")
            return rows
        raise AssertionError("unreachable")  # the last attempt returns or raises

    def closes(self, symbol: str, start: date, end: date, *, ticker: str | None = None) -> Closes:
        from purser import clock, inert

        inert.refuse()  # a copy started inert calls out to no one (decision 200)
        end = min(end, clock.utc_today() - timedelta(days=1))  # today's bar is still open
        if start > end:
            return Closes()
        name = (ticker or self.ticker(symbol)).upper()
        raw = self._series(symbol, name, start, end, "none")
        if not raw:
            return Closes()
        return _td_closes(raw, self._series(symbol, name, start, end, "all"), start, end)


def coinbase_pair(symbol: str, alias: str | None = None) -> str:
    """The Coinbase product a crypto symbol is priced as (decision 239): its
    ``coinbase`` alias when one is set; else the symbol itself when it
    already reads as a pair (``BTC-USD``); else ``{SYMBOL}-USD``. Only USD
    pairs: a pair with another quote currency is a ValueError."""
    name = (alias or "").strip().upper() or symbol.strip().upper()
    if not _PAIR.match(name.replace(".", "")):
        raise ValueError(f"{name!r} is not a Coinbase pair: give the coin and USD, such as BTC-USD")
    base, dash, quote_currency = name.rpartition("-")
    if not dash:
        return f"{name}-{CRYPTO_QUOTE}"
    if quote_currency != CRYPTO_QUOTE:
        raise ValueError(
            f"{name} is priced in {quote_currency}; only USD pairs are priced (such as "
            f"{base}-{CRYPTO_QUOTE})"
        )
    return name


def _candle_rows(symbol: str, status: int, text: str, start: date, end: date) -> Closes:
    """Coinbase's daily candles as closes in [start, end]. Each candle is
    ``[time, low, high, open, close, volume]``, newest first, ``time`` the
    UTC midnight (epoch seconds) that opens the day: its close is that
    date's close. Floats never touch a price (``parse_float=Decimal``); a
    close that does not fit a price is dropped and counted; a malformed or
    non-positive row is skipped."""
    try:
        body = json.loads(text, parse_float=Decimal)
    except ValueError:
        raise PriceFetchError(symbol, status, "not JSON") from None
    if not isinstance(body, list):
        raise PriceFetchError(symbol, status, "unexpected response")
    out = Closes()
    for row in body:
        if not isinstance(row, list) or len(row) < 5:
            continue
        stamp, raw_close = row[0], row[4]
        if isinstance(stamp, bool) or not isinstance(stamp, int):
            continue
        if isinstance(raw_close, bool) or not isinstance(raw_close, Decimal | int):
            continue
        try:
            day = datetime.fromtimestamp(stamp, UTC).date()
        except (OverflowError, OSError, ValueError):
            continue
        if not start <= day <= end:
            continue
        close = _close(raw_close)
        if close is None:
            out.dropped += 1
            out.dropped_days.append(day)
            continue
        if close <= 0:
            continue
        out.append((day, close))
    out.sort()
    return out


class CoinbaseProvider:
    """Coinbase Exchange daily candles for crypto symbols (#1211, decision
    239): ``GET /products/{PAIR}/candles?granularity=86400&start&end``.
    Public market data: no key, so nothing secret travels.

    A UTC day's candle closes at the next UTC midnight; the day still open
    (today's UTC date) and anything later are never asked for, so no
    unfinished close is stored. A request holds at most 300 candles, so a
    long window is asked in pages of ``PAGE_DAYS``, oldest first, with a
    pause between pages: Coinbase asks that historical rates are not polled
    often (a first backfill of a few years is a handful of pages per coin;
    after that the daily job asks for a day or two)."""

    name = COINBASE
    probe_symbol = "BTC-USD"
    base_url = "https://api.exchange.coinbase.com/products"
    TIMEOUT = 20.0
    PAGE_DAYS = 300  # candles per request (Coinbase's limit)
    PAGE_PAUSE_SECONDS = 1.0
    USER_AGENT = "Purser (self-hosted personal finance)"

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        timeout: float = TIMEOUT,
        pause: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._timeout = timeout
        self._pause = pause

    def __repr__(self) -> str:
        return "CoinbaseProvider()"

    @staticmethod
    def ticker(symbol: str) -> str:
        return coinbase_pair(symbol)

    def _get(self, symbol: str, url: str, params: dict[str, str]) -> httpx.Response:
        headers = {"Accept": "application/json", "User-Agent": self.USER_AGENT}
        try:
            if self._client is not None:
                return self._client.get(url, params=params, headers=headers)
            with httpx.Client(timeout=self._timeout) as client:
                return client.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise PriceFetchError(symbol, None, type(exc).__name__) from None

    def closes(self, symbol: str, start: date, end: date, *, ticker: str | None = None) -> Closes:
        from purser import clock, inert

        inert.refuse()  # a copy started inert calls out to no one (decision 200)
        try:
            pair = coinbase_pair(symbol, ticker)
        except ValueError:
            raise PriceFetchError(symbol, None, "not a USD pair") from None
        end = min(end, clock.utc_today() - timedelta(days=1))  # today's day is still open
        out = Closes()
        url = f"{self.base_url}/{quote(pair, safe='-')}/candles"
        page_start = start
        first = True
        while page_start <= end:
            page_end = min(page_start + timedelta(days=self.PAGE_DAYS - 1), end)
            if not first:
                self._pause(self.PAGE_PAUSE_SECONDS)
            first = False
            params = {
                "granularity": "86400",
                "start": f"{page_start.isoformat()}T00:00:00Z",
                "end": f"{page_end.isoformat()}T00:00:00Z",
            }
            resp = self._get(symbol, url, params)
            if resp.status_code == 404:
                raise PriceFetchError(symbol, 404, "not found")
            if resp.status_code == 429:
                raise PriceFetchError(symbol, 429, "rate limited")
            if resp.status_code != 200:
                raise PriceFetchError(symbol, resp.status_code, "refused")
            page = _candle_rows(symbol, resp.status_code, resp.text, page_start, page_end)
            out.extend(page)
            out.dropped += page.dropped
            out.dropped_days += page.dropped_days
            page_start = page_end + timedelta(days=1)
        return out
