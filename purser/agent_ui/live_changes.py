"""Project committed change-audit rows onto the browser notification stream."""

from collections import defaultdict
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, SessionTransaction

from purser.admin.service import may_manage_token
from purser.agent_ui.live_listener import Notice, publish
from purser.db import id_in
from purser.models import AgentRequest, AgentRequestClaim, ApiToken, AuditLog

_AUDIT_IDS = "agent_ui_live_audit_ids"
_MAX_ENTITIES = 100

# Only on-screen highlight targets carry IDs. Other writes can refresh the page.
_HIGHLIGHT_ENTITIES = frozenset({"account", "budget", "schedule", "transaction", "position", "lot"})


def collect(session: Session, audit_id: UUID) -> None:
    session.info.setdefault(_AUDIT_IDS, []).append(audit_id)


def clear(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:
        session.info.pop(_AUDIT_IDS, None)


def notify_changes(session: Session) -> None:
    ids = session.info.get(_AUDIT_IDS)
    if not ids or session.in_nested_transaction():
        return

    from purser import transaction_identity

    session.flush()
    rows = session.execute(
        select(
            AuditLog.entity_type,
            AuditLog.entity_id,
            AuditLog.actor_kind,
            AuditLog.actor_token_id,
        ).where(
            id_in(AuditLog.id, ids),
            # Request mutations have their own notice and change no ledger rows.
            AuditLog.entity_type != "agent_request",
            # A provider fetch refreshes once through its final price.fetch
            # audit row, after the fetched closes have been projected.
            AuditLog.action != "price.closes",
        )
    ).all()
    if not rows:
        return
    transaction_ids = {
        row.entity_id for row in rows if row.entity_type == "transaction" and row.entity_id
    }
    public_ids = transaction_identity.references(session, transaction_ids)
    groups: dict[UUID | None, set[tuple[str, UUID]]] = defaultdict(set)
    for row in rows:
        if row.entity_id is not None and row.entity_type in _HIGHLIGHT_ENTITIES:
            entity_id = (
                public_ids.get(row.entity_id, row.entity_id)
                if row.entity_type == "transaction"
                else row.entity_id
            )
            groups[row.actor_token_id if row.actor_kind == "api" else None].add(
                (row.entity_type, entity_id)
            )

    from purser.live.topics import topics_for_entities

    # The coarse topics this commit touched (#1331): /live re-runs the
    # subscriptions whose routes read one of them.
    notice: Notice = {
        "type": "changed",
        "topics": sorted(topics_for_entities({row.entity_type for row in rows})),
    }
    if len(set().union(*groups.values())) > _MAX_ENTITIES or not groups:
        notice["bulk"] = True
    else:
        claims = _claims_at_write(session, {actor for actor in groups if actor is not None})
        notice["groups"] = [
            {
                "token_id": str(actor) if actor else None,
                "entities": [(kind, str(entity_id)) for kind, entity_id in sorted(entities)],
                **({"request_ids": claims[actor]} if actor in claims else {}),
            }
            for actor, entities in groups.items()
        ]
    # Recheck auth on each notice, including ID-free notices for user and
    # token changes. No identity from those changes goes on the wire.
    publish(session, notice)


def _claims_at_write(session: Session, tokens: set[UUID]) -> dict[UUID, list[str]]:
    if not tokens:
        return {}
    claims: dict[UUID, list[str]] = defaultdict(list)
    # audit.record uses PostgreSQL's transaction time for AuditLog.at. Read
    # the same half-open claim windows Purser's record uses at that instant.
    at = func.now()
    end = func.coalesce(
        AgentRequestClaim.ended_at, func.least(AgentRequest.lease_until, func.clock_timestamp())
    )
    rows = session.execute(
        select(AgentRequestClaim.token_id, AgentRequestClaim.request_id)
        .join(AgentRequest, AgentRequest.id == AgentRequestClaim.request_id)
        .where(
            AgentRequestClaim.claimed_at <= at,
            at < end,
            id_in(AgentRequestClaim.token_id, tokens),
        )
        .order_by(AgentRequestClaim.request_id)
    )
    for token_id, request_id in rows:
        claims[token_id].append(str(request_id))
    return claims


def browser_messages(session: Session, actor: ApiToken, notice: Notice) -> list[Notice]:
    """Only project the allowed ledger changes, never raw audit activity."""
    if notice.get("bulk"):
        return [{"type": "changed", "bulk": True}]
    messages = []
    for group in notice.get("groups", ()):
        entities = [
            {"type": kind, "id": entity_id}
            for kind, entity_id in group["entities"]
            if kind in _HIGHLIGHT_ENTITIES
        ]
        if not entities:
            continue
        message: Notice = {"type": "changed", "entities": entities}
        if group.get("token_id"):
            token = session.get(ApiToken, UUID(group["token_id"]))
            if token and may_manage_token(session, actor, token):
                message["token_id"] = group["token_id"]
        if group.get("request_ids"):
            message["request_ids"] = group["request_ids"]
        messages.append(message)
    return messages
