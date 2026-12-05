"""Which audit row is the latest (#940 item 2): ``audit.latest_first`` orders
by ``seq``, the order rows were written in, when rows carry one. ``at`` is the
writing transaction's start, so a request that began before a short import and
wrote after it must still be the newer row."""

import uuid
from datetime import timedelta

from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from purser import audit
from purser.models import AuditLog
from tests.conftest import now


def _row(session: Session, tag: str, *, at_offset: timedelta, seq: bool = True) -> uuid.UUID:
    """One change row; ``seq=False`` writes it as a row from before 0083."""
    values = {
        "action": f"test.{tag}",
        "entity_type": "transaction",
        "entity_id": uuid.uuid4(),
        "kind": audit.KIND_CHANGE,
        "at": now() + at_offset,
        # An explicit NULL: the ORM would leave the column to its default.
        **({} if seq else {"seq": None}),
    }
    return session.execute(insert(AuditLog).values(**values).returning(AuditLog.id)).scalar_one()


def _order(session: Session, ids: list[uuid.UUID]) -> list[uuid.UUID]:
    stmt = select(AuditLog.id).where(AuditLog.id.in_(ids)).order_by(*audit.latest_first())
    return list(session.scalars(stmt))


def test_the_row_written_last_is_latest_whatever_its_transaction_began(
    db_session: Session,
) -> None:
    import_row = _row(db_session, "import", at_offset=timedelta(0))
    # Written after the import, by a transaction that began a moment before it.
    request_row = _row(db_session, "request", at_offset=-timedelta(milliseconds=300))

    assert _order(db_session, [import_row, request_row]) == [request_row, import_row]


def test_rows_from_before_seq_sort_older_by_their_time(db_session: Session) -> None:
    new = _row(db_session, "new", at_offset=timedelta(0))
    legacy_late = _row(db_session, "legacy-late", at_offset=-timedelta(days=1), seq=False)
    legacy_early = _row(db_session, "legacy-early", at_offset=-timedelta(days=2), seq=False)

    assert _order(db_session, [legacy_early, new, legacy_late]) == [
        new,
        legacy_late,
        legacy_early,
    ]
