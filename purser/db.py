"""SQLAlchemy engine and session plumbing."""

import uuid
from collections.abc import Collection, Iterator
from functools import lru_cache
from typing import Annotated, Any

from fastapi import Depends
from sqlalchemy import ColumnElement, Engine, all_, any_, create_engine, event, literal
from sqlalchemy.dialects.postgresql import ARRAY, TEXT
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session, sessionmaker

from purser.config import get_settings

_UUID_ARRAY = ARRAY(PG_UUID(as_uuid=True))
_TEXT_ARRAY = ARRAY(TEXT)


def id_in(column: Any, ids: Collection[uuid.UUID]) -> ColumnElement[bool]:
    """``column = ANY(:ids)``, the ids bound as ONE array parameter. An IN
    list binds one parameter per id, and the driver refuses a statement with
    more than 65,535 (issue #924): a removal of a long history must not stop
    at a row count."""
    return column == any_(literal(list(ids), _UUID_ARRAY))  # type: ignore[no-any-return]


def id_not_in(column: Any, ids: Collection[uuid.UUID]) -> ColumnElement[bool]:
    """``column <> ALL(:ids)``, as :func:`id_in` (true for an empty list)."""
    return column != all_(literal(list(ids), _UUID_ARRAY))  # type: ignore[no-any-return]


def text_in(column: Any, values: Collection[str]) -> ColumnElement[bool]:
    """``column = ANY(:values)`` for text (content hashes), as :func:`id_in`."""
    return column == any_(literal(list(values), _TEXT_ARRAY))  # type: ignore[no-any-return]


# The pool has a connection for every thread of the process that can use one
# at once (#941): anyio's worker threads, which run the sync routes, their
# dependencies, the audit writes and the MCP tools (anyio's default, 40), and
# the in-process scheduler's (APScheduler's default, 10). Connections past
# POOL_SIZE are opened while in use and closed after. A request that still
# finds every connection taken waits POOL_TIMEOUT seconds, not SQLAlchemy's
# 30, and is answered 503 "try again" (api.app.pool_busy_handler).
POOL_SIZE = 10
MAX_OVERFLOW = 40
POOL_TIMEOUT = 5
# What one serve process can hold at once (its pool and its live listener),
# and about what the worker's scheduler threads use (decision 376).
SERVE_PROCESS_CONNECTIONS = POOL_SIZE + MAX_OVERFLOW + 1
WORKER_CONNECTIONS = 10


@lru_cache
def get_engine() -> Engine:
    # hide_parameters: a database error's text (logged when a job or a sync
    # fails) names the statement but never its bound values, which can be a
    # row's figures or a provider's ids (#688 slice 2 review, L3).
    engine = create_engine(
        get_settings().database_url,
        pool_pre_ping=True,
        hide_parameters=True,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT,
    )
    event.listen(engine, "connect", _jit_off)
    return engine


def _jit_off(dbapi_connection: Any, _record: Any) -> None:
    """JIT compilation off on each new connection (#1433): Purser's statements
    are short reads and writes, but the planner cannot estimate a recursive
    lineage walk, prices it far above jit_above_cost and compiles it on every
    run: on a 6,000-row account the register's review count spent 0.5 s of
    0.8 s compiling. A session-level SET, outside any transaction so a
    rollback keeps it, rather than a startup ``options`` parameter, which
    would replace one the database URL sets and which some poolers refuse."""
    autocommit = dbapi_connection.autocommit
    dbapi_connection.autocommit = True
    try:
        with dbapi_connection.cursor() as cursor:
            cursor.execute("SET jit = off")
    finally:
        dbapi_connection.autocommit = autocommit


@lru_cache
def get_sessionmaker() -> sessionmaker[Session]:
    maker = sessionmaker(bind=get_engine(), expire_on_commit=False)
    # Structural consumer for the balance watermark (decision 38): every
    # session from this maker recomputes stored running balances at commit
    # when a writer marked it dirty. Registered here so the app, jobs, CLI,
    # and tests all inherit it; Alembic binds its own connection and runs
    # the same recompute explicitly in its backfill.
    from purser import balances
    from purser.agent_ui import live_changes

    event.listen(maker, "before_commit", balances.on_before_commit)
    event.listen(maker, "before_commit", live_changes.notify_changes)
    event.listen(maker, "after_transaction_end", live_changes.clear)
    return maker


def consistent_read(session: Session) -> None:
    """Read the ledger and its bank evidence from one committed snapshot.

    Call before querying, after the request's authentication commit. The
    session keeps its normal lifetime and no second connection is needed.
    """
    session.connection(execution_options={"isolation_level": "REPEATABLE READ"})


def get_session() -> Iterator[Session]:
    """FastAPI dependency yielding a request-scoped session."""
    with get_sessionmaker()() as session:
        yield session


# A route's session, closed when the route returns, before its response is
# sent (scope "function", #941). The audit middleware writes the call's row
# and background tasks run while the response is sent, each in a session of
# its own; with FastAPI's default ("request") the route's session kept its
# connection until after that, so every request needed two connections at
# once and a burst of them exhausted the pool. Routes and the auth dependency
# all take this one alias: FastAPI caches a dependency per scope, so a
# get_session of the other scope in the same request would be a second
# session (tests/test_db_pool.py checks every route).
DbSession = Annotated[Session, Depends(get_session, scope="function")]
