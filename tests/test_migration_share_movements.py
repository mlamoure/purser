"""Migration 0087 (issue #688 slice 2): share movements append-only with
their sign and cancellation shapes, the opening cash table, the Plaid Item's
history-pull columns (backfilled from the link's time), and a downgrade that
refuses while a movement or an opening cash exists. Migration 0095 (decision
193): a cancellation recorded as Plaid states it, and a downgrade that
refuses while one is stored. Migration 0096 (decision 194) drops the opening
cash table. Runs against a scratch database in the
session's Postgres container."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

DB = "purser_share_movements"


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
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    command.upgrade(cfg, "0086")
    yield cfg, engine
    engine.dispose()
    purser.config.get_settings.cache_clear()


def _run(engine: sa.Engine, sql: str, **params: object) -> object:
    with engine.begin() as conn:
        result = conn.execute(sa.text(sql), params)
        return result.scalar() if result.returns_rows else None


def _world(engine: sa.Engine) -> tuple[object, object, object]:
    connection = _run(
        engine,
        "INSERT INTO connections (provider, credential_enc) VALUES ('plaid', 'x') RETURNING id",
    )
    fetch = _run(
        engine,
        "INSERT INTO raw_fetches (connection_id, source, content_hash, payload_enc)"
        " VALUES (:c, 'plaid', md5(random()::text), 'x') RETURNING id",
        c=connection,
    )
    account = _run(
        engine,
        "INSERT INTO accounts (name, type, path, currency) VALUES"
        " ('Example IRA', 'brokerage', 'assets.example_ira', 'USD') RETURNING id",
    )
    return connection, fetch, account


MOVE = (
    "INSERT INTO share_movements (account_id, kind, occurred_on, posted_on, symbol, quantity,"
    " cancels_id, review, source, identity_hash, cash_identity, raw_fetch_id) VALUES (:a, :k,"
    " current_date, current_date, 'AAAX', :q, :c, :r, 'plaid', md5(random()::text),"
    " md5(random()::text), :f) RETURNING id"
)


def test_movements_are_append_only_and_shaped(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    _connection, _f, _a = _world(engine)
    command.upgrade(cfg, "0087")
    _c, fetch, account = _world_after(engine)

    def move(kind: str, quantity: str, cancels: object = None, review: str | None = None) -> object:
        return _run(engine, MOVE, a=account, k=kind, q=quantity, c=cancels, r=review, f=fetch)

    buy = move("buy", "3")
    move("sell", "-2")
    move("transfer_in", "1")
    move("transfer_out", "-1")
    move("split", "-6")
    move("adjustment", "2", review="type_missing")
    for kind, quantity in (("buy", "-3"), ("sell", "2"), ("split", "0"), ("transfer_in", "-1")):
        with pytest.raises(sa.exc.IntegrityError, match="share_movements_sign"):
            move(kind, quantity)
    cancel = move("cancel", "-3", cancels=buy)
    move("cancel", "0", review="unresolved_cancel")
    with pytest.raises(sa.exc.IntegrityError, match="cancelled_once"):
        move("cancel", "-3", cancels=buy)
    with pytest.raises(sa.exc.IntegrityError, match="cancel_shape"):
        move("cancel", "-3")  # names nothing and is not unresolved
    with pytest.raises(sa.exc.IntegrityError, match="cancel_shape"):
        move("cancel", "1", review="unresolved_cancel")  # an unresolved one moves nothing
    with pytest.raises(sa.exc.IntegrityError, match="cancel_shape"):
        move("buy", "1", review="unresolved_cancel")
    with pytest.raises(sa.exc.DBAPIError, match="append-only"):
        _run(engine, "UPDATE share_movements SET symbol = 'BBBX' WHERE id = :i", i=cancel)
    # A person's resolution: one per movement, append-only, a named target
    # cancelled once.
    unresolved = move("cancel", "0", review="unresolved_cancel")
    other = move("buy", "2")
    resolve = (
        "INSERT INTO share_movement_resolutions (movement_id, action, cancels_id)"
        " VALUES (:m, :a, :c) RETURNING id"
    )
    with pytest.raises(sa.exc.IntegrityError, match="resolutions_cancels"):
        _run(engine, resolve, m=unresolved, a="cancels", c=None)
    resolution = _run(engine, resolve, m=unresolved, a="cancels", c=other)
    with pytest.raises(sa.exc.IntegrityError, match="movement_id"):
        _run(engine, resolve, m=unresolved, a="cash_only", c=None)
    with pytest.raises(sa.exc.DBAPIError, match="append-only"):
        _run(
            engine,
            "UPDATE share_movement_resolutions SET note_enc = 'x' WHERE id = :i",
            i=resolution,
        )
    opening = (
        "INSERT INTO brokerage_opening_cash (account_id, raw_fetch_id, anchor, balance_date,"
        " reported, holdings_value, target_cash, amount) VALUES (:a, :f, :n, current_date,"
        " :r, :h, :t, 0)"
    )
    with pytest.raises(sa.exc.IntegrityError, match="brokerage_opening_cash_target"):
        _run(engine, opening, a=account, f=fetch, n="broker", r=100, h=60, t=41)
    with pytest.raises(sa.exc.IntegrityError, match="brokerage_opening_cash_target"):
        _run(engine, opening, a=account, f=fetch, n="ledger", r=100, h=60, t=40)
    _run(engine, opening, a=account, f=fetch, n="ledger", r=None, h=None, t=40)


def _world_after(engine: sa.Engine) -> tuple[object, object, object]:
    connection = _run(
        engine,
        "INSERT INTO connections (provider, credential_enc) VALUES ('plaid', 'x') RETURNING id",
    )
    fetch = _run(
        engine,
        "INSERT INTO raw_fetches (connection_id, source, content_hash, payload_enc)"
        " VALUES (:c, 'plaid', md5(random()::text), 'x') RETURNING id",
        c=connection,
    )
    account = _run(
        engine,
        "INSERT INTO accounts (name, type, path, currency) VALUES"
        " ('Example 401k', 'brokerage', 'assets.example_401k', 'USD') RETURNING id",
    )
    return connection, fetch, account


def test_history_pull_backfilled_and_the_downgrade_guard(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    connection, fetch, account = _world(engine)
    _run(
        engine,
        "INSERT INTO plaid_items (connection_id, item_id, environment, products, linked_at)"
        " VALUES (:c, 'item-example-1', 'sandbox', '{investments}', now() - interval '30 days')",
        c=connection,
    )
    hand = _run(
        engine,
        "INSERT INTO accounts (name, type, path, currency, holdings_source, connection_id,"
        " external_id) VALUES ('Example plan', 'brokerage', 'assets.example_plan', 'USD',"
        " 'manual', :c, 'acct-plan') RETURNING id",
        c=connection,
    )
    command.upgrade(cfg, "0087")
    # A hand-tracked account a Plaid link already feeds takes the feed's
    # cash rows from the upgrade on (D5).
    assert _run(engine, "SELECT feed_start = current_date FROM accounts WHERE id = :i", i=hand)
    assert _run(engine, "SELECT feed_start FROM accounts WHERE id = :i", i=account) is None
    gap = _run(
        engine,
        "SELECT extract(epoch FROM history_pull_until - linked_at) FROM plaid_items"
        " WHERE connection_id = :c",
        c=connection,
    )
    assert gap == 7 * 24 * 3600  # a week after linking: long over for this Item
    # NULL: the first sync after the upgrade asks for the whole window (D2).
    assert _run(engine, "SELECT transactions_through FROM plaid_items") is None
    movement = _run(engine, MOVE, a=account, k="buy", q="1", c=None, r=None, f=fetch)
    with pytest.raises(sa.exc.DBAPIError, match="share movements or an opening cash exist"):
        command.downgrade(cfg, "0086")
    _run(engine, "DELETE FROM share_movements WHERE id = :i", i=movement)
    command.downgrade(cfg, "0086")
    command.upgrade(cfg, "0087")
    assert _run(engine, "SELECT count(*) FROM share_movements") == 0


def test_0095_records_a_cancellation_as_stated(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0095")
    _connection, fetch, account = _world(engine)
    move = (
        "INSERT INTO share_movements (account_id, kind, occurred_on, posted_on, symbol,"
        " quantity, cancels_ref, source, identity_hash, cash_identity, raw_fetch_id) VALUES"
        " (:a, :k, current_date, current_date, 'AAAX', :q, :c, 'plaid', md5(random()::text),"
        " md5(random()::text), :f) RETURNING id"
    )
    _run(engine, move, a=account, k="buy", q="3", c=None, f=fetch)
    # Any quantity Plaid states, naming a Plaid row or none; twice is two rows.
    _run(engine, move, a=account, k="cancel", q="3", c="itx-b", f=fetch)
    _run(engine, move, a=account, k="cancel", q="0", c=None, f=fetch)
    _run(engine, move, a=account, k="cancel", q="-3", c="itx-b", f=fetch)
    assert _run(engine, "SELECT to_regclass('share_movement_resolutions')") is None
    with pytest.raises(sa.exc.DBAPIError, match="a cancellation is stored"):
        command.downgrade(cfg, "0094")
    _run(engine, "DELETE FROM share_movements WHERE kind = 'cancel'")
    command.downgrade(cfg, "0094")
    assert _run(engine, "SELECT count(*) FROM share_movements WHERE review IS NULL") == 1
    command.upgrade(cfg, "0095")


def test_0096_drops_the_opening_cash_table(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0096")
    assert _run(engine, "SELECT to_regclass('brokerage_opening_cash')") is None
    command.downgrade(cfg, "0095")
    assert _run(engine, "SELECT count(*) FROM brokerage_opening_cash") == 0
    command.upgrade(cfg, "0096")
