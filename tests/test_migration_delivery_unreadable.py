"""Migration 0076 (issue #757): the downgrade never leaves a delivery the
older code would send without its subscription's filters.

A ``match_pending`` row is queued before the filters could be applied (its
event did not decrypt at fan-out). The code before 0076 has no such column
and sends every pending row, so the downgrade fails those rows first; every
other pending row stays pending. Upgrade, downgrade and upgrade again work.

Runs against a scratch database in the session's Postgres container so the
suite-wide migrated-to-head database is never touched.
"""

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

REVISION = "0076"
PREVIOUS = "0075"


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_delivery_unreadable WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_delivery_unreadable"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_delivery_unreadable"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _statuses(engine: sa.Engine) -> dict[uuid.UUID, str]:
    with engine.connect() as conn:
        return {
            row.event_id: row.status
            for row in conn.execute(sa.text("SELECT event_id, status FROM webhook_deliveries"))
        }


def test_the_downgrade_fails_rows_still_waiting_for_their_filters(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    from purser import crypto

    cfg, engine = scratch_db
    command.upgrade(cfg, REVISION)
    with engine.begin() as conn:
        user = conn.execute(
            sa.text("INSERT INTO users (email) VALUES ('events@example.com') RETURNING id")
        ).scalar_one()
        token = conn.execute(
            sa.text(
                "INSERT INTO api_tokens (user_id, name, token_hash, scopes)"
                " VALUES (:u, 'my-agent', 'hash-agent', '{read}') RETURNING id"
            ),
            {"u": user},
        ).scalar_one()
        sub = conn.execute(
            sa.text(
                "INSERT INTO event_subscriptions (handle, token_id, event_name, arguments_enc,"
                " url_enc, origin, callback_key, secret_enc, cursor_at, cursor_id, expires_at)"
                " VALUES ('sub_test', :t, 'transaction.posted', :a, :url, :o, 'key', :s, now(),"
                " :zero, now() + interval '1 day') RETURNING id"
            ),
            {
                "t": token,
                "a": crypto.encrypt('{"min_amount": "100"}'),
                "url": crypto.encrypt("https://agent-gateway.example.com/events"),
                "o": "https://agent-gateway.example.com",
                "s": crypto.encrypt("whsec_c3ludGhldGljLXNlY3JldC1mb3ItdGVzdHM="),
                "zero": uuid.UUID(int=0),
            },
        ).scalar_one()
        events = {}
        for name in ("filtered_later", "matched", "filtered_done"):
            events[name] = conn.execute(
                sa.text(
                    "INSERT INTO events (type, payload_enc) VALUES ('transaction.posted', :p)"
                    " RETURNING id"
                ),
                {"p": crypto.encrypt("{}")},
            ).scalar_one()
        for name, status, match_pending in (
            ("filtered_later", "pending", True),  # its filters are still to apply
            ("matched", "pending", False),  # an ordinary waiting delivery
            ("filtered_done", "delivered", True),  # finished: left as it is
        ):
            conn.execute(
                sa.text(
                    "INSERT INTO webhook_deliveries"
                    " (event_subscription_id, event_id, status, match_pending)"
                    " VALUES (:s, :e, :st, :m)"
                ),
                {"s": sub, "e": events[name], "st": status, "m": match_pending},
            )

    command.downgrade(cfg, PREVIOUS)
    assert _statuses(engine) == {
        events["filtered_later"]: "failed",
        events["matched"]: "pending",
        events["filtered_done"]: "delivered",
    }
    with engine.connect() as conn:
        columns = set(
            conn.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'webhook_deliveries'"
                )
            ).scalars()
        )
    assert not {"match_pending", "unreadable_since", "skipped_at"} & columns

    command.upgrade(cfg, REVISION)
    with engine.connect() as conn:
        assert (
            conn.execute(
                sa.text("SELECT count(*) FROM webhook_deliveries WHERE match_pending")
            ).scalar_one()
            == 0
        )
