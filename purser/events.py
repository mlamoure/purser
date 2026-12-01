"""Durable event emission (DESIGN §12 decision: events table, replayable).

Emitters call this inside the same DB transaction as the change; webhook
delivery consumes the table asynchronously (issue #11).
"""

import uuid
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from purser import event_registry
from purser.logging import get_logger
from purser.models import Event

log = get_logger(__name__)

# Every event type and payload key is declared in ``event_registry`` (#979).
# What a key outside its declaration does depends on where it runs:
#
# - In the test suite (STRICT, which tests/conftest.py turns on), it is
#   refused: an unregistered type, an undeclared payload key, or a decimal
#   under a key declared neither an amount nor a kept decimal raises, and is
#   also recorded in VIOLATIONS, so a test fails even when its emitter runs
#   inside a savepoint that never fails a sync.
# - In a running instance, the write never fails over it: the event is
#   recorded as emitted and the problem is logged once per process at error
#   level, naming the type and the key. Privacy fails safe instead: GET
#   /events gives a token without admin scope only what the registry declares
#   (an unregistered type's payload is left out whole) and names what it left
#   out (``event_registry.declared_only``); MCP events/poll and agent webhooks
#   serve only the catalog's closed projections of registered types; admin
#   webhooks carry the stored payload, as they always have.
STRICT = False
VIOLATIONS: list[str] = []
_LOGGED: set[tuple[str, str]] = set()


def _undeclared(type_: str, payload: dict[str, Any]) -> list[str]:
    declared = event_registry.REGISTRY.get(type_)
    if declared is None:
        return [f"event type {type_!r} is not declared in purser/event_registry.py"]
    return declared.problems(payload)


def _log_once(type_: str, problems: list[str]) -> None:
    fresh = [p for p in problems if (type_, p) not in _LOGGED]
    if fresh:
        _LOGGED.update((type_, p) for p in fresh)
        log.error(
            "event not declared: recorded, and left out for tokens without admin scope",
            event_type=type_,
            problems=fresh,
        )


def emit(
    session: Session,
    *,
    type_: str,
    entity_type: str | None = None,
    entity_id: uuid.UUID | None = None,
    payload: dict[str, Any] | None = None,
    dedup_key: str | None = None,
) -> None:
    """Append an event. ``payload`` is encrypted at rest (#137); ``dedup_key``
    is a plaintext structural id (transfer pair key, forecast shortfall key)
    that the once-only emit guards filter on — a JSONB path over the encrypted
    payload can no longer serve that lookup. The type and its payload keys
    are declared in ``event_registry``: refused in tests (``STRICT``),
    logged and recorded in a running instance (see above)."""
    problems = _undeclared(type_, payload or {})
    if problems:
        if STRICT:
            VIOLATIONS.extend(problems)
            if type_ not in event_registry.REGISTRY:
                raise event_registry.UnregisteredEvent("; ".join(problems))
            raise event_registry.UndeclaredPayload("; ".join(problems))
        _log_once(type_, problems)
    session.add(
        Event(
            type=type_,
            entity_type=entity_type,
            entity_id=entity_id,
            payload=payload or {},
            dedup_key=dedup_key,
        )
    )


def emit_once(
    session: Session,
    *,
    type_: str,
    dedup_key: str,
    entity_type: str | None = None,
    entity_id: uuid.UUID | None = None,
    payload: dict[str, Any] | None = None,
) -> bool:
    """Emit unless an event of ``type_`` with ``dedup_key`` already exists;
    returns whether it emitted. The check and the insert run under a
    transaction-scoped advisory lock of the pair, so two runs that overlap
    (the daily job and an admin's fetch-now) cannot both emit (#405): the
    second waits for the first to commit, then sees its row."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"{type_}\x1f{dedup_key}"},
    )
    seen = session.execute(
        select(Event.id).where(Event.type == type_, Event.dedup_key == dedup_key).limit(1)
    ).first()
    if seen is not None:
        return False
    emit(
        session,
        type_=type_,
        entity_type=entity_type,
        entity_id=entity_id,
        payload=payload,
        dedup_key=dedup_key,
    )
    session.flush()
    return True
