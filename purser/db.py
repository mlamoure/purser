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


@lru_cache
def get_engine() -> Engine:
    # hide_parameters: a database error's text (logged when a job or a sync
    # fails) names the statement but never its bound values, which can be a
    # row's figures or a provider's ids (#688 slice 2 review, L3).
    return create_engine(
        get_settings().database_url,
        pool_pre_ping=True,
        hide_parameters=True,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT,
    )


@lru_cache
def get_sessionmaker() -> sessionmaker[Session]:
    maker = sessionmaker(bind=get_engine(), expire_on_commit=False)
    # Structural consumer for the balance watermark (decision 38): every
    # session from this maker recomputes stored running balances at commit
    # when a writer marked it dirty. Registered here so the app, jobs, CLI,
    # and tests all inherit it; Alembic binds its own connection and runs
    # the same recompute explicitly in its backfill.
    from purser import balances

    event.listen(maker, "before_commit", balances.on_before_commit)
    return maker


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
