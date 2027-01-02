"""Shared fixtures: a real Postgres via testcontainers, migrated to head.

Never SQLite — the schema depends on ltree, JSONB, triggers, and NUMERIC
semantics.
"""

import base64
import os
import socket
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx2
import pytest
from fastapi.testclient import TestClient
from hypothesis import strategies as st
from psycopg.errors import LockNotAvailable
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from testcontainers.postgres import PostgresContainer

import purser.clock
import purser.config
import purser.db
from purser.admin.setup_code import generate as _generate_setup_code

# The per-test time limit's handler (#1444): a hang fails the test, Hypothesis
# examples included. The limit itself is in pyproject.toml; pytester runs the
# handler's own test (tests/test_timeouts.py).
pytest_plugins = ("tests.timeouts", "pytester")

# The suite runs with the default household time zone (UTC, decision 105).
# Pin the test process to UTC as well, so that anything host-local agrees
# with the ledger day on any host: a developer box in New York at 19:30 is
# already tomorrow in UTC. Tests read the day from ``today()`` below, never
# from ``date.today()``; tests of the time-zone setting itself
# (tests/test_ledger_day.py) pin purser.clock to their own instant.
os.environ["TZ"] = "UTC"
time.tzset()

# Every test that drives the MCP server through a real client passes this to
# its HTTP client. A tool result arrives on a response stream, and httpx2's
# default 5-second timeout cuts a slow call short on a busy CI runner; the MCP
# client then reports only "SSE stream ended without a response" (#1111).
# These are the MCP SDK's own defaults for the client it would build itself.
MCP_HTTP_TIMEOUT = httpx2.Timeout(30.0, read=300.0)


# One clock per test (#533). The application reads the ledger day through
# purser.clock; a test that built its dates from the live clock (worse, from
# a module constant set at import) disagreed with it as soon as a run crossed
# UTC midnight. ``pinned_clock`` (autouse) freezes purser.clock at the moment
# the test starts, and ``now()`` / ``today()`` read that same instant, so a
# test's fixtures and the code under test always agree on the day, however
# long the run. The instant is the real one, not a fixed date, because
# instants (audit ``at``, ``created_at``, token expiry) are deliberately not
# the ledger day and still come from the live clock and Postgres ``now()``
# (decision 105); only a test whose own few seconds straddle midnight can see
# one of those on the next day. tests/test_midnight.py moves the clock across
# midnight on purpose, and keeps import-time and live day reads out of tests/.
_LIVE_CLOCK = purser.clock._utc_now


class PinnedClock:
    """The instant purser.clock answers with during one test. A test moves
    it with ``set`` or ``advance``; nothing else does."""

    def __init__(self, instant: datetime) -> None:
        self.instant = instant

    def __call__(self) -> datetime:
        return self.instant

    def set(self, instant: datetime) -> None:
        if instant.tzinfo is None:
            raise ValueError("the pinned clock takes an aware instant")
        self.instant = instant

    def advance(self, delta: timedelta) -> None:
        self.instant += delta


@pytest.fixture(autouse=True)
def pinned_clock(monkeypatch: pytest.MonkeyPatch) -> PinnedClock:
    """Freeze purser.clock for this test at the moment it starts."""
    pinned = PinnedClock(datetime.now(UTC))
    monkeypatch.setattr(purser.clock, "_utc_now", pinned)
    return pinned


@pytest.fixture(autouse=True)
def strict_events(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every event a test emits is checked against its declaration in
    ``purser.event_registry`` (#979): an undeclared payload key, or a decimal
    under a key declared neither an amount nor a kept decimal, fails the test
    that emitted it, even when the emitter runs inside a savepoint that never
    fails a sync (``events.VIOLATIONS``)."""
    import purser.events

    monkeypatch.setattr(purser.events, "STRICT", True)
    purser.events.VIOLATIONS.clear()
    yield
    found = list(purser.events.VIOLATIONS)
    purser.events.VIOLATIONS.clear()
    if found:  # a test that provokes one on purpose clears them itself
        pytest.fail("events emitted outside their declaration: " + "; ".join(sorted(set(found))))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def free_port_pair() -> tuple[int, int]:
    """Hold the first socket while choosing the second so the ports differ."""
    with socket.socket() as first:
        first.bind(("127.0.0.1", 0))
        return int(first.getsockname()[1]), free_port()


def now() -> datetime:
    """This test's instant: what purser.clock answers right now. Only valid
    inside a test (a module constant would freeze the import's clock, #533)."""
    if purser.clock._utc_now is _LIVE_CLOCK:
        raise RuntimeError(
            "now()/today() read the per-test pinned clock: call them inside a test,"
            " never at import time (#533)"
        )
    return purser.clock._utc_now()


def today() -> date:
    """This test's day: the UTC date of ``now()``, which is the ledger day in
    the suite's default household time zone."""
    return now().date()


# Encryption at rest is required (issue #93): the key must exist before
# migrations run (0007 seeds the canary + encrypts the backfill with it).
# One fixed key for the whole suite; tests that exercise missing/rotated
# keys pop or swap it and restore this value. The key is derived from a
# readable 32-byte phrase rather than written out as a random-looking literal,
# so the source holds nothing a secret scanner mistakes for a real key.
TEST_ENCRYPTION_KEY = base64.urlsafe_b64encode(b"purser-test-suite-key-not-secret").decode()


# The test database is thrown away after the run, so it gets no crash safety:
# durability off and the data directory in memory. Most tests start with
# reset_db, a TRUNCATE ... CASCADE that otherwise waits on fsync for every
# table it empties — about 250 ms per test with the defaults, under 20 ms with
# this (#502). The semantics the suite relies on (ltree, JSONB, triggers,
# NUMERIC, transactions) are unchanged; only what survives a crash is.
TEST_POSTGRES_COMMAND = "postgres -c fsync=off -c synchronous_commit=off -c full_page_writes=off"


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    container = (
        PostgresContainer("postgres:16", driver="psycopg")
        .with_command(TEST_POSTGRES_COMMAND)
        .with_tmpfs_mount("/var/lib/postgresql/data")
    )
    with container as pg:
        yield pg.get_connection_url()


@pytest.fixture(scope="session")
def migrated_engine(database_url: str) -> Iterator[Engine]:
    os.environ["PURSER_DATABASE_URL"] = database_url
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    purser.db.get_engine.cache_clear()
    purser.db.get_sessionmaker.cache_clear()

    from purser.cli import run_migrations

    run_migrations()
    yield purser.db.get_engine()


@pytest.fixture
def no_benchmarks(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No performance benchmark to fetch (#1344): the price job then asks
    only for what holdings need, as the price tests that count its calls
    expect. The default (SPY) is tested on its own."""
    monkeypatch.setenv("PURSER_PRICE_BENCHMARKS", "")
    purser.config.get_settings.cache_clear()
    yield
    monkeypatch.undo()
    purser.config.get_settings.cache_clear()


@pytest.fixture
def db_session(migrated_engine: Engine) -> Iterator[Session]:
    with purser.db.get_sessionmaker()() as session:
        yield session
        session.rollback()


@pytest.fixture
def client(migrated_engine: Engine) -> Iterator[TestClient]:
    from purser.api.app import create_app

    with TestClient(create_app()) as c:
        yield c


# The first-run admin most API tests act as. Tests of the login flow itself
# need the raw credentials; everything else takes ``admin_client``.
ADMIN_CREDENTIALS = {"email": "admin@example.com", "password": "correct-horse-battery"}

# First-run setup needs the code ``purser serve`` prints at start (#657).
# No test starts ``serve``, so ``reset_db`` leaves a pristine instance the way
# ``serve`` would: with this code outstanding. Made by the product's own
# generator once per test process; nothing here is a fixed secret.
TEST_SETUP_CODE = _generate_setup_code()
# The body of ``POST /auth/setup`` for the first-run admin.
ADMIN_SETUP = {**ADMIN_CREDENTIALS, "setup_code": TEST_SETUP_CODE}


# The tables reset_db truncates. CASCADE also empties every table holding a
# foreign key into this set; tests/test_reset_db.py accounts for the rest.
RESET_TABLES = (
    "users",
    "accounts",
    "payees",
    "events",
    "suggestions",
    "webhook_subscriptions",
    "app_settings",
    "net_worth_daily",
    # Global, no foreign key into the set above (#390).
    "security_prices",
    "price_answered",
    "security_settings",
    "security_mixes",  # asset mixes (#1345)
    "target_mixes",  # target mixes (#1347); a scope's may have no account
    # References connections, which reset_db keeps (#560).
    "ignored_feed_accounts",
    # Keyed by stable_id, no foreign key (#1487).
    "transaction_memos",
    "category_choices",
    "tags",  # and, by their foreign keys, transaction_tags and posting_tags
)


# How long reset_db's TRUNCATE waits for a lock before it fails (#1419). An
# emptying takes milliseconds; a wait this long is a connection left open.
RESET_LOCK_TIMEOUT = "10s"


def _open_transactions(engine: Engine) -> list[str]:
    """The state and last statement of every other connection to this
    database inside a transaction: what holds the locks reset_db waits on."""
    from sqlalchemy import text

    with engine.connect() as conn:
        return [
            f"{state}: {query}"
            for state, query in conn.execute(
                text(
                    "SELECT state, query FROM pg_stat_activity"
                    " WHERE datname = current_database() AND pid <> pg_backend_pid()"
                    " AND xact_start IS NOT NULL"
                )
            )
        ]


def reset_db(engine: Engine) -> None:
    """Wipe identity + ledger tables back to a pristine instance.

    ``clean_db`` is this as a fixture. Hypothesis tests call it directly at
    the top of each example: a function-scoped fixture runs once per test,
    not once per example.

    connections/raw_fetches are deliberately left alone — raw_fetches is
    append-only (TRUNCATE is trigger-blocked), so feed tests create fresh
    rows instead of resetting. ``KEPT`` in tests/test_reset_db.py lists every
    table that survives, with the reason.
    """
    from sqlalchemy import text

    import purser.appsettings

    with engine.begin() as conn:
        # TRUNCATE waits for every lock on these tables. A connection an
        # earlier test left idle in transaction holds one until it is closed,
        # which can be never: the wait stalled a whole run (#1419). Give up
        # after RESET_LOCK_TIMEOUT and name the holders instead.
        conn.execute(text(f"SET LOCAL lock_timeout = '{RESET_LOCK_TIMEOUT}'"))
        try:
            conn.execute(text(f"TRUNCATE {', '.join(RESET_TABLES)} CASCADE"))
        except OperationalError as exc:
            if not isinstance(exc.orig, LockNotAvailable):
                raise
            raise RuntimeError(
                f"reset_db waited {RESET_LOCK_TIMEOUT} for a lock another connection holds;"
                f" open transactions: {_open_transactions(engine)}"
            ) from exc
        # A pristine instance also has no dirty balance cursors (#146): the
        # post-write consumers may have materialized days for a PRIOR test's
        # ledger, and a stale cursor would smear into the next test.
        conn.execute(
            text(
                "UPDATE balance_watermark SET running_dirty_from = NULL, networth_dirty_from = NULL"
            )
        )
    # A pristine instance is waiting for its setup code (#657): replace
    # whatever the previous test left (nothing, once its admin was created).
    from purser.models import SetupCode

    with purser.db.get_sessionmaker()() as session:
        session.execute(text("DELETE FROM setup_code"))
        session.add(SetupCode(id=True, code=TEST_SETUP_CODE))
        session.commit()
    # The overrides cache is process-global with a TTL; a stale entry would
    # leak one test's config into the next.
    purser.appsettings.invalidate()


@pytest.fixture
def clean_db(migrated_engine: Engine) -> None:
    """A pristine instance for this test (see ``reset_db``)."""
    reset_db(migrated_engine)


@pytest.fixture
def admin_client(clean_db: None, client: TestClient) -> TestClient:
    """A pristine instance whose first-run admin is signed in on ``client``."""
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
    return client


# Currencies for multi-currency ledger tests. The zero-sum invariant holds per
# (transaction, currency) in core (balance_by_currency) and in the DB trigger
# (GROUP BY transaction_id, currency); the service refuses mixed-currency
# transactions, but the invariant itself must hold for any mix.
LEDGER_CURRENCIES = ("USD", "EUR", "CAD", "JPY")

_leg_amounts = st.decimals(
    min_value=Decimal("-9999999.9999"),
    max_value=Decimal("9999999.9999"),
    allow_nan=False,
    allow_infinity=False,
    places=4,
).filter(lambda d: d != 0)


@st.composite
def balanced_multi_currency(draw: st.DrawFn) -> list[tuple[str, Decimal]]:
    """Legs ``(currency, amount)`` of one balanced transaction: 1-3 distinct
    currencies, each with 1-4 random nonzero legs closed by a balancing leg,
    the whole list shuffled. Every currency sums to zero; no leg is zero (when
    a currency's random legs already cancel, it needs no closing leg)."""
    currencies = draw(
        st.lists(st.sampled_from(LEDGER_CURRENCIES), min_size=1, max_size=3, unique=True)
    )
    legs: list[tuple[str, Decimal]] = []
    for currency in currencies:
        amounts = draw(st.lists(_leg_amounts, min_size=1, max_size=4))
        closing = -sum(amounts, Decimal(0))
        if closing != 0:
            amounts.append(closing)
        legs.extend((currency, amount) for amount in amounts)
    return list(draw(st.permutations(legs)))
