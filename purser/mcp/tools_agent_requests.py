"""Tools for answering requests from the Purser UI."""

from typing import Annotated, Any
from uuid import UUID

from pydantic import Field

from purser import privacy
from purser.agent_ui import changes as change_service
from purser.agent_ui import requests, settings
from purser.agent_ui.schemas import (
    ActivityIn,
    ActivityText,
    AnswerIn,
    AnswerText,
    Change,
    Outcome,
    Ref,
    ReleaseIn,
    RequestStatus,
    SuggestionText,
)
from purser.db import consistent_read
from purser.mcp._registry import McpAuthError, _principal, _run, _token_row, audited_tool

_CONTENT = privacy.Emits(payee=True, narrative=True, rule_text=True)
_ENTITY = "agent_request"


def _agent(session: Any, *, hear: bool = True) -> Any:
    token = _token_row(session, _principal())
    if token is None or token.kind != "api":
        raise McpAuthError("An API token with read access is required")
    if hear:
        settings.hear(session, token)
        session.commit()
    return token


@audited_tool(kind="read", entity=_ENTITY, scope="read", emits=_CONTENT, opaque_inputs=True)
async def list_agent_requests(
    status: RequestStatus = "queued",
    limit: Annotated[int, Field(ge=1, le=100)] = 30,
) -> list[dict[str, Any]]:
    """Poll for requests from the Purser UI. Queued requests are oldest first.
    Each item carries its ID, mode, anchor kinds, and a short text preview."""

    def run(session: Any) -> list[dict[str, Any]]:
        _agent(session)
        return [
            item.model_dump(mode="json")
            for item in requests.list_items(
                session,
                status=status,
                limit=limit,
                agent=True,
                withheld=privacy.current_withheld.get(),
            )
        ]

    return await _run(run, project_transaction_ids=False)


@audited_tool(kind="write", entity=_ENTITY, scope="read", emits=_CONTENT, opaque_inputs=True)
async def claim_agent_request(id: UUID) -> dict[str, Any]:
    """Claim a request for 15 minutes and read its prompt and thread. Pass the
    returned claim_id to progress, answer or release calls. working_on is the
    current message's ID. Earlier answers identify their message in in_reply_to.
    One token holds each request, and your token can hold several requests."""

    def run(session: Any) -> dict[str, Any]:
        token = _agent(session)
        return requests.claim(
            session, id, token, withheld=privacy.current_withheld.get()
        ).model_dump(mode="json")

    return await _run(run, project_transaction_ids=False)


@audited_tool(kind="write", entity=_ENTITY, scope="read", emits=privacy.NOTHING, opaque_inputs=True)
async def post_agent_activity(id: UUID, claim_id: UUID, text: ActivityText) -> dict[str, Any]:
    """Post a short progress line and renew your claim's lease. When working
    on several requests, report when you switch between them."""

    def run(session: Any) -> dict[str, Any]:
        token = _agent(session)
        return requests.activity(
            session,
            id,
            token,
            ActivityIn(
                claim_id=claim_id,
                text=text,
            ),
        ).model_dump(mode="json")

    return await _run(run, project_transaction_ids=False)


@audited_tool(kind="write", entity=_ENTITY, scope="read", emits=privacy.NOTHING, opaque_inputs=True)
async def answer_agent_request(
    id: UUID,
    claim_id: UUID,
    text: AnswerText,
    changes: Annotated[list[Change], Field(max_length=200)] | None = None,
    refs: Annotated[list[Ref], Field(max_length=50)] | None = None,
    suggested_change: SuggestionText | None = None,
    outcome: Outcome = "answered",
) -> dict[str, Any]:
    """Answer a request and complete your claim. On a change request pass
    changes as a list of kind, id and note (empty when nothing changed).
    For an audited payee change, report kind "payee" with the ID from
    agent_request_changes. Payees are supported in changes only.
    On a question you can suggest a change. Any reply added during your
    claim goes back in the queue as a follow-up."""

    def run(session: Any) -> dict[str, Any]:
        token = _agent(session)
        return requests.answer(
            session,
            id,
            token,
            AnswerIn(
                claim_id=claim_id,
                text=text,
                changes=changes,
                refs=refs,
                suggested_change=suggested_change,
                outcome=outcome,
            ),
        ).model_dump(mode="json")

    return await _run(run, project_transaction_ids=False)


@audited_tool(kind="write", entity=_ENTITY, scope="read", emits=privacy.NOTHING, opaque_inputs=True)
async def release_agent_request(
    id: UUID,
    claim_id: UUID,
    reason: SuggestionText | None = None,
) -> dict[str, Any]:
    """Return a request to the queue. Optionally give the person a short reason."""

    def run(session: Any) -> dict[str, Any]:
        token = _agent(session)
        return requests.release(
            session,
            id,
            token,
            ReleaseIn(
                claim_id=claim_id,
                reason=reason,
            ),
        ).model_dump(mode="json")

    return await _run(run, project_transaction_ids=False)


@audited_tool(kind="read", entity=_ENTITY, scope="read", emits=_CONTENT, opaque_inputs=True)
async def agent_request_changes(id: UUID) -> dict[str, Any]:
    """Read the reported changes, the token's ledger audit record during its
    claim windows, and any individual undo tool calls. Each record row has an
    answer_id and a reference label when one resolves. A released or expired
    attempt's writes go with the next answer, and answer_id is null while a
    write is waiting for an answer. Before and after values can show clearing
    marks and schedule estimate and payment modes. Overlap means the same
    token held another request at the same time."""

    def run(session: Any) -> dict[str, Any]:
        consistent_read(session)
        token = _agent(session, hear=False)
        return change_service.get(
            session,
            id,
            token,
            withheld=privacy.current_withheld.get(),
        ).model_dump(mode="json")

    return await _run(run, project_transaction_ids=False)
