"""``balances.defer_marks`` (#797 review): a write of many rows holds its
balance marks and makes each kind once, at its earliest date, so nothing a
later change to the write path marks is lost. Dates come from the pinned
clock (#533)."""

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from purser import balances
from tests.conftest import today


def _cursors(session: Session) -> tuple[object, object]:
    row = session.execute(
        text("SELECT running_dirty_from, networth_dirty_from FROM balance_watermark")
    ).one()
    return row[0], row[1]


@pytest.fixture
def clean_marks(clean_db: None, db_session: Session) -> Session:
    db_session.execute(
        text("UPDATE balance_watermark SET running_dirty_from = NULL, networth_dirty_from = NULL")
    )
    db_session.flush()
    return db_session


def test_the_earliest_date_of_each_kind_is_marked_once_the_block_ends(
    clean_marks: Session,
) -> None:
    session = clean_marks
    day = today()
    with balances.defer_marks(session):
        balances.mark_dirty(session, day - timedelta(days=3))
        balances.mark_dirty(session, day - timedelta(days=9))
        balances.mark_dirty(session, day - timedelta(days=20), networth_only=True)
        # Nothing is marked while the block runs.
        assert _cursors(session) == (None, None)
        assert not session.info.get("balances_dirty")
    assert _cursors(session) == (day - timedelta(days=9), day - timedelta(days=20))
    assert session.info.get("balances_dirty") is True


def test_a_block_that_raises_marks_nothing(clean_marks: Session) -> None:
    session = clean_marks
    with pytest.raises(RuntimeError), balances.defer_marks(session):
        balances.mark_dirty(session, today())
        raise RuntimeError("the write failed")
    assert _cursors(session) == (None, None)
    # The block left nothing behind: a later mark is made at once.
    balances.mark_dirty(session, today())
    assert _cursors(session) == (today(), today())


def test_a_block_inside_another_is_refused_and_the_outer_one_keeps_its_dates(
    clean_marks: Session,
) -> None:
    session = clean_marks
    day = today()
    with balances.defer_marks(session):
        balances.mark_dirty(session, day - timedelta(days=5))
        with pytest.raises(RuntimeError, match="already holding"), balances.defer_marks(session):
            pass
        balances.mark_dirty(session, day)
    assert _cursors(session) == (day - timedelta(days=5), day - timedelta(days=5))
