"""A large commit stays fast on a connection that knew a nearly empty ledger (#1661)."""

from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from tests.test_categorize_set import _row
from tests.test_categorize_set import seeded as seeded

TABLES = ("transactions", "postings")


@pytest.fixture
def no_autovacuum(migrated_engine: Engine) -> Iterator[None]:
    """Only the test decides when the tables are analyzed."""

    def autovacuum(setting: str) -> None:
        with migrated_engine.begin() as conn:
            for table in TABLES:
                conn.execute(text(f"ALTER TABLE {table} {setting}"))

    autovacuum("SET (autovacuum_enabled = false)")
    yield
    autovacuum("RESET (autovacuum_enabled)")


@pytest.mark.usefixtures("seeded", "no_autovacuum")
def test_a_large_commit_does_not_keep_the_plan_of_a_nearly_empty_ledger(
    db_session: Session, migrated_engine: Engine
) -> None:
    _row(db_session)
    db_session.commit()
    with migrated_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text(f"VACUUM ANALYZE {', '.join(TABLES)}"))
    # Enough runs on this connection for Postgres to keep a plan.
    for _ in range(12):
        _row(db_session)
        db_session.commit()
    for _ in range(400):
        _row(db_session)
    # Run the check as a statement, which a time limit covers (a commit is not
    # covered). With the kept plan it takes about half a minute; planned for
    # the row, well under a second.
    db_session.execute(text("SET LOCAL statement_timeout = '10s'"))
    db_session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    db_session.commit()
