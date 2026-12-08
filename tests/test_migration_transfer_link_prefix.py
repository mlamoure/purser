"""Migration 0107 (issue #1191, decision 236): a transfer_link rule may carry a
payee prefix (``match_field='payee'``, ``match_mode='prefix'``) instead of a
payee scope, never both, and no other text match.

The downgrade restores the old shape: a prefix rule loses its text, and one
that was active is disabled first (it would otherwise link the whole pair
without the activation confirm), as 0030's downgrade does for a payee scope.

Runs against a scratch database in the session's Postgres container so the
suite-wide migrated-to-head database is never touched. Synthetic data only.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import IntegrityError

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_link_prefix WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_link_prefix"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_link_prefix"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _accounts_and_payee(conn: sa.Connection) -> tuple[object, object, object]:
    from purser import crypto

    a, b = (
        conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, path) VALUES (:n, :t, CAST(:p AS ltree))"
                " RETURNING id"
            ),
            {"n": name, "t": type_, "p": path},
        ).scalar_one()
        for name, type_, path in (
            ("Checking", "checking", "assets.checking"),
            ("Reserve", "savings", "assets.reserve"),
        )
    )
    payee = conn.execute(
        sa.text("INSERT INTO payees (name_enc, name_bidx) VALUES (:n, 'bidx') RETURNING id"),
        {"n": crypto.encrypt("Example Payee")},
    ).scalar_one()
    return a, b, payee


INSERT = (
    "INSERT INTO rules (type, state, pair_account_a, pair_account_b, match_field, match_mode,"
    " match_text_enc, payee_scope_id) VALUES ('transfer_link', :state, :a, :b, :field, :mode,"
    " :text, :scope) RETURNING id"
)


def _insert(engine: sa.Engine, **params: object) -> object | None:
    from purser import crypto

    values = {
        "state": "draft",
        "field": "payee",
        "mode": "prefix",
        "text": crypto.encrypt("alex example iat"),
        "scope": None,
        **params,
    }
    try:
        with engine.begin() as conn:
            return conn.execute(sa.text(INSERT), values).scalar_one()
    except IntegrityError:
        return None


def test_upgrade_allows_a_prefix_and_downgrade_restores_the_shape(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0106")
    with engine.begin() as conn:
        a, b, payee = _accounts_and_payee(conn)
    assert _insert(engine, a=a, b=b) is None  # 0106 refuses any text on a pair

    command.upgrade(cfg, "0107")
    active = _insert(engine, a=a, b=b, state="active")
    draft = _insert(engine, a=a, b=b)
    assert active is not None and draft is not None
    # A payee field and a prefix only; a prefix or a payee scope, never both.
    assert _insert(engine, a=a, b=b, field="description") is None
    assert _insert(engine, a=a, b=b, mode="contains") is None
    assert _insert(engine, a=a, b=b, mode="equals") is None
    assert _insert(engine, a=a, b=b, scope=payee) is None
    assert _insert(engine, a=a, b=b, field=None, mode=None, text=None, scope=payee) is not None

    command.downgrade(cfg, "0106")
    with engine.connect() as conn:
        rows = {
            row.id: row
            for row in conn.execute(
                sa.text("SELECT id, state, match_field, match_text_enc FROM rules")
            )
        }
    assert rows[active].state == "disabled"
    assert rows[draft].state == "draft"
    assert all(r.match_field is None and r.match_text_enc is None for r in rows.values())

    command.upgrade(cfg, "0107")  # upgrade, downgrade, upgrade
    assert _insert(engine, a=a, b=b) is not None
