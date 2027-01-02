"""Audit logging — every mutation writes audit_log.

Since issue #122 the log also covers every authenticated READ. Rows come in
three kinds (DESIGN §9):

- ``read`` / ``write`` — **call rows**: one per authenticated HTTP request
  (``purser.api.middleware``) or MCP tool call (``audited_tool``), carrying a
  ``detail`` payload (method/path or tool/args, status, duration, row count).
- ``change`` — the per-entity before/after rows ``record()`` has always
  written, now stamped with the surrounding call's ``request_id``.

Integration responses are durably recorded before release (#525). Browser
activity remains best-effort; mutations retain their in-transaction record.
Completion receipts never rewrite original evidence. Retention is configured.
"""

import base64
import binascii
import threading
import time
import uuid
from collections.abc import Sequence
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Select, func, insert, select, text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from purser.logging import get_logger
from purser.models import ApiToken, AuditLog, AuditReceipt, User

log = get_logger(__name__)
_health_lock = threading.Lock()
_health: dict[str, Any] = {
    "since": datetime.now(UTC).isoformat(),
    "failures": 0,
    "last_failure": None,
}


class CaptureUnavailable(RuntimeError):
    """No response data may be released when durable evidence is unavailable."""


def capture_health() -> dict[str, Any]:
    with _health_lock:
        return dict(_health)


def _capture_failed() -> None:
    with _health_lock:
        _health["failures"] += 1
        _health["last_failure"] = datetime.now(UTC).isoformat()


KIND_READ = "read"
KIND_WRITE = "write"
KIND_CHANGE = "change"

# One request_id per HTTP request / MCP tool call; set by the capture layer
# so change rows written anywhere downstream group under their call row.
current_request_id: ContextVar[uuid.UUID | None] = ContextVar(
    "audit_current_request_id", default=None
)

# Virtual sessions split on this much inactivity per actor (DESIGN §9).
SESSION_GAP_MINUTES = 30

# detail-payload caps: values are clipped, and the whole args/query dict is
# dropped to a marker if it still serializes too large. Raw tokens/headers
# never enter a detail payload.
_VALUE_CLIP = 200
_DICT_BYTE_CAP = 2048

_PRUNE_BATCH = 5000
_PRUNE_MAX_BATCHES = 200

# route first-segment -> entity_type for call rows (fallback: the segment).
_ENTITY_SEGMENTS = {
    "accounts": "account",
    "audit": "audit",
    "auth": "auth",
    "budgets": "budget",
    "categories": "category",
    "categorize": "categorize",
    "config": "config",
    "connections": "connection",
    "events": "event",
    "forecast": "forecast",
    "holdings": "holding",
    "import": "import",
    "matching": "match",
    "networth": "networth",
    "payees": "payee",
    "position-events": "position",
    "positions": "position",
    "prices": "price",
    "schedules": "schedule",
    "tags": "tag",
    "tokens": "api_token",
    "rules": "rule",
    "transactions": "transaction",
    "users": "user",
    "webhooks": "webhook",
}


def latest_first() -> tuple[Any, Any]:
    """ORDER BY terms for audit rows, newest first: ``seq``, the order rows
    were written in (#824 round 3, #940). Not ``at``: that is the writing
    transaction's start, so a request that began before a short import and
    wrote after it would sort as the older. Rows from before ``seq`` existed
    (NULL) are all older than those that have one, and sort by ``at``."""
    return AuditLog.seq.desc().nulls_last(), AuditLog.at.desc()


def oldest_first() -> tuple[Any, Any]:
    """``latest_first`` reversed: oldest first, so the last row read wins."""
    return AuditLog.seq.asc().nulls_first(), AuditLog.at.asc()


def record(
    session: Session,
    *,
    actor_token_id: uuid.UUID | None,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    """Append a change row in the caller's transaction (atomic with the change)."""
    from purser.agent_ui.live_changes import collect

    with session.no_autoflush:
        by = _actor_values(session, actor_token_id)
        values = _change_values(session, by, action, entity_type, entity_id, before, after)
    session.add(AuditLog(**values))
    collect(session, values["id"])


def record_many(
    session: Session,
    *,
    actor_token_id: uuid.UUID | None,
    action: str,
    entity_type: str,
    changes: Sequence[tuple[uuid.UUID, dict[str, Any], dict[str, Any]]],
) -> None:
    """``record`` for one action on many things, each ``(entity_id, before,
    after)``: the same rows in the same order, written in one batch (#1728)."""
    from purser.agent_ui.live_changes import collect

    if not changes:
        return
    with session.no_autoflush:
        by = _actor_values(session, actor_token_id)
        rows = [_change_values(session, by, action, entity_type, *change) for change in changes]
    session.execute(insert(AuditLog), rows)
    for row in rows:
        collect(session, row["id"])


def _actor_values(session: Session, actor_token_id: uuid.UUID | None) -> dict[str, Any]:
    """What a change row says of who made it."""
    from purser.sharing import identity

    actor = session.get(ApiToken, actor_token_id) if actor_token_id else None
    who = identity(session, actor) if actor else {"kind": "system", "name": "System"}
    return {
        "actor_token_id": actor_token_id,
        "detail": {"identity": who},
        "actor_kind": who["kind"],
        "integration_id": actor.integration_id if actor else None,
        "channel": "system" if actor is None else None,
    }


def _change_values(
    session: Session,
    by: dict[str, Any],
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | None,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> dict[str, Any]:
    # before_after is encrypted (#137); lift the replacement transaction id into
    # its own plaintext column so provenance-badge lookups filter without
    # decrypting every audit row. Every writer that records a reversal pair puts
    # replacement_id in `after`, so this one seam populates the column.
    replacement_id: uuid.UUID | None = None
    if after is not None:
        raw = after.get("replacement_id")
        if isinstance(raw, str):
            replacement_id = uuid.UUID(raw)
        elif isinstance(raw, uuid.UUID):
            replacement_id = raw
    from purser.sharing import account_ids, summarize

    change_summary = summarize({"before": before, "after": after})
    accounts = account_ids(session, change_summary)
    if entity_type == "account" and entity_id and entity_id not in accounts:
        accounts.append(entity_id)
    return {
        **by,
        "id": uuid.uuid4(),
        "action": action,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "before_after": {"before": before, "after": after},
        "replacement_id": replacement_id,
        "kind": KIND_CHANGE,
        "request_id": current_request_id.get(),
        "outcome": "changed",
        "account_ids": accounts,
        "data_types": change_summary["data_types"],
    }


def clip_values(mapping: dict[str, Any]) -> dict[str, Any] | None:
    """Clip a query/args mapping for a detail payload: stringify + cap each
    value, cap the whole dict, never include credential material."""
    clipped: dict[str, str] = {}
    for key, value in mapping.items():
        if key.lower() in {"authorization", "token", "password"}:
            continue
        raw = value if isinstance(value, str) else repr(value)
        clipped[key] = raw[:_VALUE_CLIP]
    if not clipped:
        return None
    import json

    if len(json.dumps(clipped)) > _DICT_BYTE_CAP:
        return {"_truncated": f"{len(clipped)} values over {_DICT_BYTE_CAP}B cap"}
    return clipped


def entity_for_path(path_template: str) -> str:
    """Entity type for a call row, from the route's path template."""
    segment = path_template.strip("/").split("/", 1)[0]
    return _ENTITY_SEGMENTS.get(segment, segment or "system")


def capture_failed() -> None:
    """Count a call row that could not be written (shown as capture health)."""
    _capture_failed()


def add_call(
    session: Session,
    *,
    actor_token_id: uuid.UUID,
    kind: str,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | None,
    request_id: uuid.UUID,
    detail: dict[str, Any],
    disclosed: list[str] | None = None,
    channel: str | None = None,
    outcome: str | None = None,
    row_id: uuid.UUID | None = None,
    receipt: str | None = None,
) -> uuid.UUID:
    """Add one call row to ``session`` (the caller commits) and return its id.
    ``record_call`` is this in a transaction of its own; a caller that must
    write the row together with its own change (a webhook delivery marked
    delivered, #735) uses this directly. ``receipt`` also adds the row's
    completion record in the same transaction."""
    from purser.sharing import account_ids, identity

    row_id = row_id or uuid.uuid4()
    token = session.get(ApiToken, actor_token_id)
    who = detail.get("identity") or (identity(session, token) if token else {})
    summary = detail.get("sharing") or {}
    record = detail.get("privacy")
    session.add(
        AuditLog(
            id=row_id,
            actor_token_id=actor_token_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            before_after=None,
            kind=kind,
            request_id=request_id,
            detail={**detail, "identity": who},
            disclosed=disclosed or None,
            channel=channel,
            outcome=outcome,
            actor_kind=who.get("kind"),
            integration_id=uuid.UUID(who["integration_id"]) if who.get("integration_id") else None,
            data_types=summary.get("data_types"),
            account_ids=account_ids(session, summary),
            privacy_requested=record.get("requested") if record else None,
            identifiable=record.get("identifiable") if record else None,
        )
    )
    if receipt is not None:
        session.flush()
        session.add(AuditReceipt(event_id=row_id, state=receipt))
    return row_id


def record_call(
    *,
    actor_token_id: uuid.UUID,
    kind: str,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | None,
    request_id: uuid.UUID,
    detail: dict[str, Any],
    disclosed: list[str] | None = None,
    channel: str | None = None,
    outcome: str | None = None,
    strict: bool = False,
) -> uuid.UUID | None:
    """Persist with bounded, idempotent retries; strict callers withhold on failure."""
    from purser.db import get_sessionmaker

    row_id = uuid.uuid4()
    for attempt in range(3):
        try:
            with get_sessionmaker()() as session:
                if session.get(AuditLog, row_id) is not None:
                    return row_id  # a commit acknowledgment was lost
                add_call(
                    session,
                    actor_token_id=actor_token_id,
                    kind=kind,
                    action=action,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    request_id=request_id,
                    detail=detail,
                    disclosed=disclosed,
                    channel=channel,
                    outcome=outcome,
                    row_id=row_id,
                )
                session.commit()
            return row_id
        except PoolTimeout:
            break  # the pool already waited; waiting again only delays the answer (#941)
        except Exception:
            if attempt < 2:
                time.sleep(0.02 * (attempt + 1))
    _capture_failed()
    log.error("audit capture unavailable", action=action)
    if strict:
        raise CaptureUnavailable(
            "Audit capture unavailable; response data was withheld. A requested change may "
            "already have completed. Check its state before retrying a write."
        )
    return None


def record_receipt(event_id: uuid.UUID | None, state: str = "returned") -> None:
    """Completion can fail independently: absent receipt means delivery uncertain."""
    if event_id is None:
        return
    from sqlalchemy.dialects.postgresql import insert

    from purser.db import get_sessionmaker

    for attempt in range(3):
        try:
            with get_sessionmaker()() as session:
                session.execute(
                    insert(AuditReceipt)
                    .values(event_id=event_id, state=state)
                    .on_conflict_do_nothing()
                )
                session.commit()
            return
        except PoolTimeout:
            break  # as record_call
        except Exception:
            if attempt < 2:
                time.sleep(0.02 * (attempt + 1))
    _capture_failed()
    log.error("audit completion receipt unavailable")


# --------------------------------------------------------------------------
# Query helpers (admin /audit API)
# --------------------------------------------------------------------------


def encode_cursor(at: datetime, row_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{at.isoformat()}|{row_id}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID] | None:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        at_str, id_str = raw.split("|", 1)
        return datetime.fromisoformat(at_str), uuid.UUID(id_str)
    except (ValueError, binascii.Error):
        return None


def audit_query(
    *,
    kind: str | None = None,
    actor_token_id: uuid.UUID | None = None,
    unattributed: bool = False,
    action: str | None = None,
    entity_type: str | None = None,
    entity_id: uuid.UUID | None = None,
    request_id: uuid.UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    disclosed: bool = False,
    privacy_requested: bool = False,
    identifiable: bool = False,
) -> Select[AuditLog]:
    stmt = select(AuditLog)
    if privacy_requested:
        # Calls that asked to withhold fields: the privacy feature in use (#613).
        stmt = stmt.where(func.cardinality(AuditLog.privacy_requested) > 0)
    if identifiable:
        # Calls whose answer returned payees, descriptions or amounts (#613).
        stmt = stmt.where(func.cardinality(AuditLog.identifiable) > 0)
    if disclosed:
        # Calls that asked for external identifiers with include and got them
        # (#437, #613).
        stmt = stmt.where(AuditLog.disclosed.is_not(None))
    if kind is not None:
        stmt = stmt.where(AuditLog.kind == kind)
    if actor_token_id is not None:
        stmt = stmt.where(AuditLog.actor_token_id == actor_token_id)
    if unattributed:
        stmt = stmt.where(AuditLog.actor_token_id.is_(None))
    if action is not None:
        stmt = stmt.where(AuditLog.action == action)
    if entity_type is not None:
        stmt = stmt.where(AuditLog.entity_type == entity_type)
    if entity_id is not None:
        stmt = stmt.where(AuditLog.entity_id == entity_id)
    if request_id is not None:
        stmt = stmt.where(AuditLog.request_id == request_id)
    if since is not None:
        stmt = stmt.where(AuditLog.at >= since)
    if until is not None:
        stmt = stmt.where(AuditLog.at <= until)
    return stmt


def list_sessions(
    session: Session,
    *,
    since: datetime,
    until: datetime | None = None,
    actor_token_id: uuid.UUID | None = None,
    before: datetime | None = None,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Aggregate audit rows into virtual sessions: per actor, a new session
    starts after SESSION_GAP_MINUTES of silence. NULL actors (scheduler jobs)
    group the same way and render as "System"."""
    params: dict[str, Any] = {
        "since": since,
        "until": until,
        "actor": str(actor_token_id) if actor_token_id else None,
        "before": before,
        "limit": limit,
        "gap": f"{SESSION_GAP_MINUTES} minutes",
    }
    rows = session.execute(
        text(
            """
            WITH scoped AS (
                SELECT actor_token_id, at, kind
                FROM audit_log
                WHERE at >= :since
                  AND (CAST(:until AS timestamptz) IS NULL OR at <= :until)
                  AND (CAST(:actor AS uuid) IS NULL OR actor_token_id = :actor)
            ), marked AS (
                SELECT actor_token_id, at, kind,
                    CASE
                        WHEN LAG(at) OVER w IS NULL THEN 1
                        WHEN at - LAG(at) OVER w > CAST(:gap AS interval) THEN 1
                        ELSE 0
                    END AS new_session
                FROM scoped
                WINDOW w AS (PARTITION BY actor_token_id ORDER BY at)
            ), numbered AS (
                SELECT actor_token_id, at, kind,
                    SUM(new_session) OVER (
                        PARTITION BY actor_token_id ORDER BY at
                        ROWS UNBOUNDED PRECEDING
                    ) AS session_no
                FROM marked
            )
            SELECT actor_token_id,
                MIN(at) AS started_at,
                MAX(at) AS ended_at,
                COUNT(*) FILTER (WHERE kind = 'read') AS reads,
                COUNT(*) FILTER (WHERE kind = 'write') AS writes,
                COUNT(*) FILTER (WHERE kind = 'change') AS changes
            FROM numbered
            GROUP BY actor_token_id, session_no
            HAVING CAST(:before AS timestamptz) IS NULL OR MAX(at) < :before
            ORDER BY ended_at DESC
            LIMIT :limit
            """
        ),
        params,
    ).all()

    token_ids = {r.actor_token_id for r in rows if r.actor_token_id is not None}
    labels: dict[uuid.UUID, tuple[str, str, str | None]] = {}
    if token_ids:
        for token, owner_email in session.execute(
            select(ApiToken, User.email)
            .join(User, ApiToken.user_id == User.id)
            .where(ApiToken.id.in_(token_ids))
        ).all():
            labels[token.id] = (token.name, token.kind, owner_email)

    out: list[dict[str, Any]] = []
    for r in rows:
        name, token_kind, email = labels.get(r.actor_token_id, (None, None, None))
        out.append(
            {
                "actor_token_id": r.actor_token_id,
                "token_name": name if r.actor_token_id else "System",
                "token_kind": token_kind if r.actor_token_id else "system",
                "user_email": email,
                "started_at": r.started_at,
                "ended_at": r.ended_at,
                "reads": r.reads,
                "writes": r.writes,
                "changes": r.changes,
            }
        )
    return out


# --------------------------------------------------------------------------
# Retention
# --------------------------------------------------------------------------


def prune_expired(now: datetime | None = None) -> int:
    """Delete audit rows older than the configured retention, in id-batches
    so the constant call-row insert stream never waits on a long lock."""
    from purser import appsettings
    from purser.db import get_sessionmaker

    retention = appsettings.effective().audit_retention_days
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention)
    total = 0
    with get_sessionmaker()() as session:
        for _ in range(_PRUNE_MAX_BATCHES):
            result = session.execute(
                text(
                    "DELETE FROM audit_log WHERE id IN ("
                    "SELECT id FROM audit_log WHERE at < :cutoff "
                    "ORDER BY at LIMIT :batch)"
                ),
                {"cutoff": cutoff, "batch": _PRUNE_BATCH},
            )
            session.commit()
            # execute() is typed as Result; DELETE returns a CursorResult
            deleted = int(getattr(result, "rowcount", 0) or 0)
            total += deleted
            if deleted < _PRUNE_BATCH:
                break
    return total


def prune_job() -> None:
    deleted = prune_expired()
    if deleted:
        log.info("pruned audit rows", deleted=deleted)
