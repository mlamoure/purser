"""Migration 0109 (issue #1228, decision 241): the transfer_link suggestion
card is retired. Every open one is withdrawn with an audit row (the system
actor, reason ``retired``); rejected and accepted ones stay as history, and
a draft rule accepted from a card stays a draft.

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

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_retire_link_cards WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_retire_link_cards"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_retire_link_cards"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def test_open_cards_are_withdrawn_with_an_audit_row_and_history_stays(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    from purser import crypto

    cfg, engine = scratch_db
    command.upgrade(cfg, "0108")
    with engine.begin() as conn:
        a, b = (
            conn.execute(
                sa.text(
                    "INSERT INTO accounts (name, type, path) VALUES (:n, :t, CAST(:p AS ltree))"
                    " RETURNING id"
                ),
                {"n": name, "t": "checking", "p": path},
            ).scalar_one()
            for name, path in (("Checking", "assets.checking"), ("Reserve", "assets.reserve"))
        )
        ids = {}
        for status, kind in (
            ("open", "transfer_link"),
            ("rejected", "transfer_link"),
            ("accepted", "transfer_link"),
            ("open", "trade_rule"),
        ):
            ids[(status, kind)] = conn.execute(
                sa.text(
                    "INSERT INTO suggestions (kind, source, status, fingerprint,"
                    " subject_account_id, counterparty_account_id, draft_enc)"
                    " VALUES (:k, :src, :s, :f, :a, :b, :d) RETURNING id"
                ),
                {
                    "k": kind,
                    "src": "mark" if kind == "trade_rule" else "confirm",
                    "s": status,
                    "f": f"fp-{status}-{kind}",
                    "a": a,
                    "b": b,
                    "d": crypto.encrypt_json({}),
                },
            ).scalar_one()
        draft_rule = conn.execute(
            sa.text(
                "INSERT INTO rules (type, state, pair_account_a, pair_account_b)"
                " VALUES ('transfer_link', 'draft', :a, :b) RETURNING id"
            ),
            {"a": a, "b": b},
        ).scalar_one()

    command.upgrade(cfg, "0109")
    with engine.connect() as conn:
        status = dict(conn.execute(sa.text("SELECT id, status FROM suggestions")).all())
        audits = conn.execute(
            sa.text(
                "SELECT entity_id, actor_token_id, before_after_enc, actor_kind, channel,"
                " outcome FROM audit_log WHERE action = 'suggestion.withdraw'"
            )
        ).all()
        rule_state = conn.execute(
            sa.text("SELECT state FROM rules WHERE id = :id"), {"id": draft_rule}
        ).scalar_one()
    assert status[ids[("open", "transfer_link")]] == "withdrawn"
    assert status[ids[("rejected", "transfer_link")]] == "rejected"
    assert status[ids[("accepted", "transfer_link")]] == "accepted"
    assert status[ids[("open", "trade_rule")]] == "open"
    ((entity, actor, payload, actor_kind, channel, outcome),) = audits
    assert entity == ids[("open", "transfer_link")] and actor is None
    # As audit.record writes a system withdrawal.
    assert (actor_kind, channel, outcome) == ("system", "system", "changed")
    assert crypto.decrypt_json(bytes(payload))["after"]["reason"] == "retired"
    assert rule_state == "draft"

    command.downgrade(cfg, "0108")  # a no-op: the cards stay withdrawn
    with engine.connect() as conn:
        again = conn.execute(
            sa.text("SELECT status FROM suggestions WHERE id = :id"),
            {"id": ids[("open", "transfer_link")]},
        ).scalar_one()
    assert again == "withdrawn"
