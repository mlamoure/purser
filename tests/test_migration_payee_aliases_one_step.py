"""Migration 0148 (#1609): every payee alias points straight at its surviving
payee, and ``rules.match_text_bidx`` goes and comes back empty."""

import uuid

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from tests.test_migration_transaction_voids import scratch_db  # noqa: F401 (fixture re-export)


def test_alias_chains_become_one_step(
    scratch_db: tuple[Config, sa.Engine],  # noqa: F811
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0147")
    # first -> second -> third -> last, one direct alias, a loop of two (the
    # service refuses one, the database does not) and a payee never renamed.
    first, second, third, last, direct, loop_a, loop_b, alone = (uuid.uuid4() for _ in range(8))
    into = {first: second, second: third, third: last, direct: last, loop_a: loop_b, loop_b: loop_a}
    with engine.begin() as conn:
        conn.execute(
            sa.text("INSERT INTO payees (id, name_enc, name_bidx) VALUES (:id, 'x', :bidx)"),
            [
                {"id": payee, "bidx": payee.hex}
                for payee in (first, second, third, last, direct, loop_a, loop_b, alone)
            ],
        )
        conn.execute(
            sa.text("UPDATE payees SET merged_into_id = :target WHERE id = :id"),
            [{"id": payee, "target": target} for payee, target in into.items()],
        )
    command.upgrade(cfg, "0148")
    with engine.connect() as conn:
        after = dict(conn.execute(sa.text("SELECT id, merged_into_id FROM payees")).tuples().all())
    assert after == {
        **into,
        first: last,
        second: last,
        third: last,
        last: None,
        alone: None,
    }
    column = sa.text(
        "SELECT count(*) FROM information_schema.columns"
        " WHERE table_name = 'rules' AND column_name = 'match_text_bidx'"
    )
    with engine.connect() as conn:
        assert conn.execute(column).scalar_one() == 0
    command.downgrade(cfg, "0147")
    with engine.connect() as conn:
        assert conn.execute(column).scalar_one() == 1
    command.upgrade(cfg, "0148")
