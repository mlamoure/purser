"""Migration 0147 (#1609, decision 443): only an archived categorize rule may
have no category, and the way down keeps such a rule."""

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import IntegrityError

from tests.test_migration_transaction_voids import scratch_db  # noqa: F401 (fixture re-export)

INSERT = sa.text("INSERT INTO rules (type, state) VALUES ('categorize', :state)")
STATES = ("draft", "active", "disabled", "archived")


def _refused(engine: sa.Engine, state: str) -> None:
    with pytest.raises(IntegrityError, match="rules_action_shape"), engine.begin() as conn:
        conn.execute(INSERT, {"state": state})


def test_only_an_archived_rule_goes_without_a_category(
    scratch_db: tuple[Config, sa.Engine],  # noqa: F811
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0146")
    for state in STATES:
        _refused(engine, state)

    command.upgrade(cfg, "0147")
    for state in STATES[:-1]:
        _refused(engine, state)
    with engine.begin() as conn:
        conn.execute(INSERT, {"state": "archived"})

    command.downgrade(cfg, "0146")
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT state FROM rules")).scalars().all() == ["archived"]
    _refused(engine, "archived")
    command.upgrade(cfg, "0147")
