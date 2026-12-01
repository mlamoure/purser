"""SQLAlchemy engine and session plumbing."""

import uuid
from collections.abc import Collection, Iterator
from functools import lru_cache
from typing import Any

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


@lru_cache
def get_engine() -> Engine:
    # hide_parameters: a database error's text (logged when a job or a sync
    # fails) names the statement but never its bound values, which can be a
    # row's figures or a provider's ids (#688 slice 2 review, L3).
    return create_engine(get_settings().database_url, pool_pre_ping=True, hide_parameters=True)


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
