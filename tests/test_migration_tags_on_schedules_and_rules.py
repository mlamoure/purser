"""Migration 0169 (#1728, decision 518): a rename rule may have no name to
show, when it only tags, and the way down keeps such a rule."""

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import IntegrityError

from tests.test_migration_transaction_voids import scratch_db  # noqa: F401 (fixture re-export)

INSERT = sa.text("INSERT INTO rules (type, state) VALUES ('rename', 'active')")


def _refused(engine: sa.Engine) -> None:
    with pytest.raises(IntegrityError, match="rules_action_shape"), engine.begin() as conn:
        conn.execute(INSERT)


def test_a_rename_rule_may_go_without_a_name(
    scratch_db: tuple[Config, sa.Engine],  # noqa: F811
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0168")
    _refused(engine)

    command.upgrade(cfg, "0169")
    with engine.begin() as conn:
        conn.execute(INSERT)
        conn.execute(sa.text("INSERT INTO tags (name, color) VALUES ('Maine', 'blue')"))
        conn.execute(sa.text("INSERT INTO rule_tags SELECT r.id, t.id FROM rules r, tags t"))

    command.downgrade(cfg, "0168")
    _refused(engine)
    command.upgrade(cfg, "0169")
    with engine.begin() as conn:
        assert conn.execute(sa.text("SELECT count(*) FROM rules")).scalar_one() == 1
        # A tag's links go with it, and with what it was on.
        conn.execute(sa.text("INSERT INTO rule_tags SELECT r.id, t.id FROM rules r, tags t"))
        conn.execute(sa.text("DELETE FROM tags"))
        assert conn.execute(sa.text("SELECT count(*) FROM rule_tags")).scalar_one() == 0
