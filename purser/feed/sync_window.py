"""Order nightly forecast snapshots around import and post-sync matching."""

from collections.abc import Iterator
from contextlib import contextmanager
from time import sleep

from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from purser.db import consistent_read, get_engine
from purser.ledger.errors import LedgerError
from purser.logging import get_logger

_LOCK = 0x7075727365720003  # ASCII "purser", then 0x0003
_SNAPSHOT_LOCK = 0x7075727365720004
log = get_logger(__name__)


@contextmanager
def _connection() -> Iterator[Connection]:
    # Keep the lock across the import and matching commits without using a
    # slot from the pool those operations need. Disconnect releases it.
    engine = create_engine(
        get_engine().url, poolclass=NullPool, isolation_level="AUTOCOMMIT", hide_parameters=True
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


@contextmanager
def through_matching() -> Iterator[None]:
    from purser.agent_ui.live_listener import publish
    from purser.live.topics import LEDGER

    with _connection() as connection:
        connection.execute(text("SELECT pg_advisory_lock_shared(:key)"), {"key": _LOCK})
        try:
            yield
        finally:
            # The last matching commit may have notified readers while the
            # gate was still held. Push again once this holder releases it.
            try:
                connection.execute(text("SELECT pg_advisory_unlock_shared(:key)"), {"key": _LOCK})
                publish(connection, {"type": "changed", "topics": [LEDGER], "bulk": True})
            except SQLAlchemyError:
                log.warning("forecast_live_notice_failed", exc_info=True)


class ForecastUpdating(LedgerError):
    """An import is still being matched, so its forecast is transient."""

    def __init__(self) -> None:
        super().__init__("The forecast is updating after a bank sync. Try again shortly.")


def start_forecast_snapshot(session: Session, *, wait: bool = False) -> None:
    consistent_read(session)
    with _connection() as connection:
        while True:
            # Serialize only the brief moment of taking a snapshot. All
            # forecast computations then run concurrently. A second reader
            # can never mistake this reader for a sync.
            connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": _SNAPSHOT_LOCK})
            try:
                if connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": _LOCK}):
                    try:
                        session.execute(text("SELECT pg_current_snapshot()"))
                    finally:
                        connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": _LOCK})
                    return
            finally:
                connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": _SNAPSHOT_LOCK})
            # Only the nightly job waits for the matching pass. It releases
            # the snapshot lock before waiting, so a read can still reply.
            if not wait:
                raise ForecastUpdating()
            sleep(0.25)
