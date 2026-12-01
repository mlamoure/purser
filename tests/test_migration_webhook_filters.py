"""Migration 0088 (issue #1014): an admin webhook that exists at the upgrade
keeps receiving corrections; a new one does not unless it asks. The
downgrade refuses while an active webhook uses what the older code would
ignore, and fails admin deliveries still waiting for their filters.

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

REVISION = "0088"
PREVIOUS = "0087"


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_webhook_filters WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_webhook_filters"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_webhook_filters"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _insert(engine: sa.Engine, url: str) -> uuid.UUID:
    with engine.begin() as conn:
        return uuid.UUID(
            str(
                conn.execute(
                    sa.text(
                        "INSERT INTO webhook_subscriptions (url, event_types)"
                        " VALUES (:u, '{*}') RETURNING id"
                    ),
                    {"u": url},
                ).scalar_one()
            )
        )


def _corrections(engine: sa.Engine) -> dict[uuid.UUID, bool]:
    with engine.connect() as conn:
        return {
            row.id: row.include_corrections
            for row in conn.execute(
                sa.text("SELECT id, include_corrections FROM webhook_subscriptions")
            )
        }


def test_existing_webhooks_keep_corrections_and_new_ones_skip_them(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, PREVIOUS)
    existing = _insert(engine, "https://receiver.example.com/existing")
    command.upgrade(cfg, REVISION)
    new = _insert(engine, "https://receiver.example.com/new")
    assert _corrections(engine) == {existing: True, new: False}
    with engine.connect() as conn:
        kind = conn.execute(
            sa.text("SELECT kind FROM webhook_subscriptions WHERE id = :i"), {"i": existing}
        ).scalar_one()
    assert kind == "generic"


def test_the_downgrade_refuses_while_an_active_webhook_filters(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    from purser import crypto

    cfg, engine = scratch_db
    command.upgrade(cfg, REVISION)
    sub = _insert(engine, "https://receiver.example.com/filtered")
    with engine.begin() as conn:
        conn.execute(
            sa.text("UPDATE webhook_subscriptions SET filters_enc = :f WHERE id = :i"),
            {"f": crypto.encrypt('{"min_amount": "100"}'), "i": sub},
        )
        event = conn.execute(
            sa.text(
                "INSERT INTO events (type, payload_enc) VALUES ('transaction.posted', :p)"
                " RETURNING id"
            ),
            {"p": crypto.encrypt("{}")},
        ).scalar_one()
        conn.execute(
            sa.text(
                "INSERT INTO webhook_deliveries (subscription_id, event_id, match_pending)"
                " VALUES (:s, :e, true)"
            ),
            {"s": sub, "e": event},
        )
    with pytest.raises(RuntimeError, match="Turn them off first"):
        command.downgrade(cfg, PREVIOUS)

    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE webhook_subscriptions SET active = false"))
    command.downgrade(cfg, PREVIOUS)
    with engine.connect() as conn:
        status = conn.execute(sa.text("SELECT status FROM webhook_deliveries")).scalar_one()
        columns = set(
            conn.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'webhook_subscriptions'"
                )
            ).scalars()
        )
    assert status == "failed"  # never sent unfiltered by the older code
    assert not {"kind", "filters_enc", "include_corrections", "auth_header_name"} & columns
    command.upgrade(cfg, REVISION)
