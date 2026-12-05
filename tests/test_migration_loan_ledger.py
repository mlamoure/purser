"""Migration 0093 (#815, decision 190): a loan's stored valuations become
entries against equity.revaluation, so its register balance on every
valuation date is what that valuation said; a closed loan still reads 0 from
its close date on; the downgrade takes the entries back out. Runs against a scratch database in the
session's Postgres. Synthetic data only."""

import importlib.util
import os
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from hypothesis import given, settings
from hypothesis import strategies as st

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY, today

DB = "purser_loan_ledger"
ROOT = Path(__file__).resolve().parent.parent


def _migration() -> ModuleType:
    path = ROOT / "migrations" / "versions" / "0093_loans_are_ledgers.py"
    spec = importlib.util.spec_from_file_location("migration_0093", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# -- the conversion rule, on synthetic registers ------------------------------

_DAY0 = date(2026, 1, 1)
_money = st.decimals(min_value=-500000, max_value=500000, places=2, allow_nan=False)


@settings(max_examples=200, deadline=None)
@given(
    rows=st.lists(st.tuples(st.integers(0, 120), _money), max_size=12),
    valued=st.dictionaries(st.integers(0, 120), _money, max_size=8),
    closed=st.one_of(st.none(), st.integers(1, 121)),
)
def test_the_register_says_what_each_valuation_said(
    rows: list[tuple[int, Decimal]], valued: dict[int, Decimal], closed: int | None
) -> None:
    conversion = _migration().conversion
    register = [(_DAY0 + timedelta(days=n), amount) for n, amount in rows]
    valuations = [
        (f"v{n}", _DAY0 + timedelta(days=n), value) for n, value in sorted(valued.items())
    ]
    closed_on = _DAY0 + timedelta(days=closed) if closed is not None else None
    entries = conversion(register, valuations, closed_on)
    after = register + [(on, amount) for on, amount, _key in entries]

    def balance(on: date) -> Decimal:
        return sum((amount for day, amount in after if day <= on), Decimal(0))

    for _key, on, value in valuations:
        if closed_on is None or on < closed_on:
            assert balance(on) == value
    if closed_on is not None:
        # From its close the loan carries only its own rows, as before.
        own = sum((amount for day, amount in register if day <= closed_on), Decimal(0))
        assert balance(closed_on) == own
    assert all(amount != 0 for _on, amount, _key in entries)


def test_the_worked_example() -> None:
    """The plan's example: rows before, between and after two valuations."""
    conversion = _migration().conversion
    d = lambda m, n: date(2026, m, n)  # noqa: E731
    rows = [(d(1, 15), Decimal("1200.00")), (d(2, 15), Decimal("1200.00"))]
    rows.append((d(3, 15), Decimal("1200.00")))
    valuations = [("a", d(2, 1), Decimal("-200000.00")), ("b", d(3, 1), Decimal("-199400.00"))]
    assert conversion(rows, valuations) == [
        (d(2, 1), Decimal("-201200.00"), "a"),
        (d(3, 1), Decimal("-600.00"), "b"),
    ]


# -- upgrade and downgrade on a database ---------------------------------------


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))
        conn.execute(sa.text(f"CREATE DATABASE {DB}"))
    admin.dispose()
    scratch_url = database_url.rsplit("/", 1)[0] + f"/{DB}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    command.upgrade(cfg, "0092")
    yield cfg, engine
    engine.dispose()
    purser.config.get_settings.cache_clear()


def _account(conn: sa.Connection, path: str, type_: str, connection: object = None) -> object:
    return conn.execute(
        sa.text(
            "INSERT INTO accounts (name, type, path, connection_id, external_id) "
            "VALUES (:n, :t, CAST(:p AS ltree), :c, :x) RETURNING id"
        ),
        {"n": path, "t": type_, "p": path, "c": connection, "x": path if connection else None},
    ).scalar_one()


def _tx(conn: sa.Connection, on: date, legs: list[tuple[object, str]]) -> None:
    tx = conn.execute(
        sa.text(
            "INSERT INTO transactions (date, status, origin) VALUES (:d, 'posted', 'human') "
            "RETURNING id"
        ),
        {"d": on},
    ).scalar_one()
    for account, amount in legs:
        conn.execute(
            sa.text(
                "INSERT INTO postings (transaction_id, account_id, amount, currency) "
                "VALUES (:t, :a, :x, 'USD')"
            ),
            {"t": tx, "a": account, "x": amount},
        )


def _valuation(conn: sa.Connection, account: object, on: date, value: str, at: datetime) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO valuations (account_id, as_of, value, source, created_at) "
            "VALUES (:a, :d, :v, 'api', :c)"
        ),
        {"a": account, "d": on, "v": value, "c": at},
    )


def _balance(engine: sa.Engine, account: object, on: date) -> Decimal:
    with engine.connect() as conn:
        return Decimal(
            conn.execute(
                sa.text(
                    "SELECT COALESCE(SUM(p.amount), 0) FROM postings p "
                    "JOIN transactions t ON t.id = p.transaction_id "
                    "WHERE p.account_id = :a AND t.date <= :d "
                    "AND t.status IN ('pending', 'posted') "
                    "AND NOT EXISTS (SELECT 1 FROM transactions x WHERE x.reverses_id = t.id)"
                ),
                {"a": account, "d": on},
            ).scalar_one()
        )


def _table_exists(engine: sa.Engine, name: str) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(sa.text("SELECT to_regclass(:n) IS NOT NULL"), {"n": name}).scalar()
        )


def test_upgrade_converts_and_the_downgrade_takes_it_back(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    d = lambda n: today() - timedelta(days=n)  # noqa: E731
    closed_at = datetime.combine(d(10), datetime.min.time(), tzinfo=UTC) + timedelta(hours=12)
    with engine.begin() as conn:
        bank = conn.execute(
            sa.text("INSERT INTO connections (provider) VALUES ('simplefin') RETURNING id")
        ).scalar_one()
        checking = _account(conn, "assets.checking", "checking")
        mortgage = _account(conn, "liabilities.mortgage", "loan", connection=bank)
        car = _account(conn, "liabilities.car", "loan")
        old = _account(conn, "liabilities.old", "loan")
        house = _account(conn, "assets.house", "property")
        # Payments before, between and after the mortgage's valuations.
        for n in (100, 45, 5):
            _tx(conn, d(n), [(checking, "-1200.0000"), (mortgage, "1200.0000")])
        _valuation(conn, mortgage, d(60), "-200000.0000", datetime(2026, 1, 1, tzinfo=UTC))
        # Two figures on one date: the later recorded is the one that counted.
        _valuation(conn, mortgage, d(30), "-199000.0000", datetime(2026, 1, 2, tzinfo=UTC))
        _valuation(conn, mortgage, d(30), "-199400.0000", datetime(2026, 1, 3, tzinfo=UTC))
        # A loan with no valuation keeps what it has.
        _tx(conn, d(20), [(checking, "-300.0000"), (car, "300.0000")])
        # A closed loan: a valuation before the close, one after (never read).
        _valuation(conn, old, d(40), "-5000.0000", datetime(2026, 1, 1, tzinfo=UTC))
        _valuation(conn, old, d(5), "-4000.0000", datetime(2026, 1, 2, tzinfo=UTC))
        conn.execute(
            sa.text("UPDATE accounts SET closed_at = :c WHERE id = :a"),
            {"c": closed_at, "a": old},
        )
        # A property valuation, unread since 0054: dropped, not converted.
        _valuation(conn, house, d(10), "1.0000", datetime(2026, 1, 1, tzinfo=UTC))
        from sqlalchemy.orm import Session

        from purser import balances

        session = Session(bind=conn)
        balances.rebuild_running(session)
        session.flush()

    command.upgrade(cfg, "0093")

    assert not _table_exists(engine, "valuations")
    assert _balance(engine, mortgage, d(61)) == Decimal("1200.00")
    assert _balance(engine, mortgage, d(60)) == Decimal("-200000.00")
    assert _balance(engine, mortgage, d(30)) == Decimal("-199400.00")
    # The payment after the latest valuation now counts (#815).
    assert _balance(engine, mortgage, d(0)) == Decimal("-198200.00")
    assert _balance(engine, car, d(0)) == Decimal("300.00")
    assert _balance(engine, old, d(40)) == Decimal("-5000.00")
    assert _balance(engine, old, d(10)) == Decimal("0")
    assert _balance(engine, house, d(0)) == Decimal("0")
    with engine.connect() as conn:
        stored = conn.execute(
            sa.text(
                "SELECT balance FROM account_running_balances WHERE account_id = :a "
                "ORDER BY date DESC LIMIT 1"
            ),
            {"a": mortgage},
        ).scalar_one()
        closed = conn.execute(
            sa.text("SELECT closed_at FROM accounts WHERE id = :a"), {"a": old}
        ).scalar_one()
    assert Decimal(stored) == Decimal("-198200.00")  # running balances re-derived
    assert closed == closed_at

    command.downgrade(cfg, "0092")

    with engine.connect() as conn:
        valuations = conn.execute(
            sa.text("SELECT account_id, as_of, value FROM valuations ORDER BY as_of")
        ).all()
    assert [(a, on, Decimal(v)) for a, on, v in valuations] == [
        (mortgage, d(60), Decimal("-200000.0000")),
        (old, d(40), Decimal("-5000.0000")),
        (mortgage, d(30), Decimal("-199400.0000")),
    ]
    # The converted entries are gone: the register is what it was.
    assert _balance(engine, mortgage, d(30)) == Decimal("2400.00")
    assert _balance(engine, mortgage, d(0)) == Decimal("3600.00")
    assert _balance(engine, old, d(0)) == Decimal("0")


def test_stored_net_worth_is_rebuilt_from_the_first_valuation(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    """Review of #1095: a loan whose valuations equal its register on their
    dates needs no entry, yet rows between and after them now count, so its
    stored net worth must be re-derived from its first valuation on."""
    cfg, engine = scratch_db
    d = lambda n: today() - timedelta(days=n)  # noqa: E731
    with engine.begin() as conn:
        checking = _account(conn, "assets.checking", "checking")
        car = _account(conn, "liabilities.car", "loan")
        _tx(conn, d(70), [(checking, "10000.0000"), (car, "-10000.0000")])
        _tx(conn, d(45), [(checking, "-500.0000"), (car, "500.0000")])
        _tx(conn, d(35), [(checking, "-500.0000"), (car, "500.0000")])
        _tx(conn, d(10), [(checking, "-500.0000"), (car, "500.0000")])
        _valuation(conn, car, d(60), "-10000.0000", datetime(2026, 1, 1, tzinfo=UTC))
        _valuation(conn, car, d(30), "-9000.0000", datetime(2026, 1, 2, tzinfo=UTC))
        # What the old engine stored: the car read its latest valuation.
        for n in range(70, -1, -1):
            cash = Decimal("10000") - Decimal("500") * sum(1 for m in (45, 35, 10) if n <= m)
            owed = (
                Decimal("-9000")
                if n <= 30
                else Decimal("-10000")
                if n <= 60
                else Decimal("-10000") + Decimal("500") * sum(1 for m in (45, 35) if n <= m)
            )
            conn.execute(
                sa.text(
                    "INSERT INTO net_worth_daily (as_of, assets, liabilities, net_worth) "
                    "VALUES (:d, :a, :l, :n)"
                ),
                {"d": d(n), "a": cash, "l": -owed, "n": cash + owed},
            )

    command.upgrade(cfg, "0093")

    with engine.connect() as conn:
        entries = conn.execute(
            sa.text(
                "SELECT count(*) FROM asset_value_changes WHERE reference LIKE 'migration-0093:%'"
            )
        ).scalar_one()
        dirty_from = conn.execute(
            sa.text("SELECT networth_dirty_from FROM balance_watermark")
        ).scalar_one()
        stored = dict(conn.execute(sa.text("SELECT as_of, net_worth FROM net_worth_daily")).all())
    assert entries == 0  # every valuation already equalled the register
    assert dirty_from is not None and dirty_from <= d(60)
    # Every stored day the readers still serve (before the watermark) equals
    # the live figure: the loan's register from its first row on.
    from sqlalchemy.orm import Session

    from purser import networth

    with Session(engine) as session:
        served = sorted(on for on in stored if on < dirty_from)
        live = networth.net_worth_on(session, served)
    assert all(Decimal(stored[on]) == live[on]["net_worth"] for on in served)
