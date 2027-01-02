"""REST routes for the shared agent queue, presentation settings and saved icon."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime

from purser import privacy
from purser.admin.auth import ReadToken, SessionToken, require_read
from purser.agent_ui import changes, prompts, requests, settings
from purser.agent_ui.errors import RequestError
from purser.agent_ui.schemas import (
    ActivityIn,
    AgentActivityOut,
    AnswerIn,
    AnswerOut,
    ChangesOut,
    ClearOut,
    CompactItem,
    CreateIn,
    PanelChangesOut,
    PanelItem,
    ReleaseIn,
    ReplyIn,
    RequestOut,
    RequestPreview,
    RequestStatus,
    SeenIn,
    StartingQuestions,
    StatusOut,
    Summary,
)
from purser.api.disclosure import disclose
from purser.config import get_settings
from purser.db import DbSession, consistent_read
from purser.live.topics import (
    AGENT_REQUESTS,
    BUDGETS,
    CLOCK,
    HOLDINGS,
    LEDGER,
    SCHEDULES,
    SETTINGS,
    TOKENS,
    WRITES,
    live,
    not_live,
)
from purser.models import ApiToken

router = APIRouter(prefix="/agent-requests", tags=["agent requests"])
presentation_router = APIRouter(tags=["agent requests"])
_CONTENT = privacy.Emits(payee=True, narrative=True, rule_text=True)
_WITHHOLD = disclose(_CONTENT)
_NO_DISCLOSURE = disclose(privacy.NOTHING)


def require_agent(token: ReadToken) -> ApiToken:
    if token.kind != "api":
        raise HTTPException(403, "An API token with read access is required")
    return token


AgentToken = Annotated[ApiToken, Depends(require_agent)]


async def request_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestError)
    return JSONResponse({"detail": str(exc)}, status_code=exc.status)


def _withheld(request: Request) -> set[str]:
    return set(request.state.disclosure.requested)


def _hear(session: DbSession, token: ApiToken) -> None:
    if token.kind == "api":
        settings.hear(session, token)
        session.commit()


@router.post("", status_code=201)
def create(body: CreateIn, token: SessionToken, session: DbSession) -> RequestOut:
    result = requests.create(session, token, body)
    session.commit()
    return result


@router.get("", dependencies=[_WITHHOLD], response_model=list[PanelItem | CompactItem])
@live(AGENT_REQUESTS)
def list_requests(
    request: Request,
    token: ReadToken,
    session: DbSession,
    status: RequestStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    before: AwareDatetime | None = None,
    for_pins: Annotated[
        bool,
        Query(
            description="For sign-ins, transaction and holding threads eligible for a row "
            "pin, newest first."
        ),
    ] = False,
    before_id: Annotated[
        UUID | None, Query(description="For sign-ins, break a pagination tie on creation time.")
    ] = None,
    before_open: Annotated[
        bool | None,
        Query(description="For the sign-in thread list, whether the cursor was queued or claimed."),
    ] = None,
) -> list[RequestPreview]:
    # A /live re-run the server starts is not the agent calling (#1331).
    if request.scope.get("purser.live") != "push":
        _hear(session, token)
    return requests.list_items(
        session,
        status=status,
        limit=limit,
        before=before,
        agent=token.kind == "api",
        withheld=_withheld(request),
        reader=token,
        for_pins=for_pins,
        before_id=before_id,
        before_open=before_open,
    )


@router.get("/summary", dependencies=[_NO_DISCLOSURE])
@live(AGENT_REQUESTS, SETTINGS, TOKENS, CLOCK)
def summary(_token: ReadToken, session: DbSession) -> Summary:
    consistent_read(session)
    return requests.summary(session)


@router.get("/questions", dependencies=[_NO_DISCLOSURE])
@live()
def starting_questions(_token: ReadToken) -> dict[str, StartingQuestions]:
    """Starting questions per pickable kind and mode, shipped with Purser
    beside the prompt templates (decision 331): text the person can send or
    edit. A kind with none is left out."""
    return prompts.starting_questions()


@router.post("/clear")
def clear(token: SessionToken, session: DbSession) -> ClearOut:
    count = requests.clear(session, token)
    session.commit()
    return ClearOut(cleared=count)


@router.get("/{id}", dependencies=[_WITHHOLD])
@live(AGENT_REQUESTS, BUDGETS, HOLDINGS, LEDGER, SCHEDULES, TOKENS)
def get(id: UUID, request: Request, token: ReadToken, session: DbSession) -> RequestOut:
    consistent_read(session)
    return requests.get_request(session, id, withheld=_withheld(request), reader=token)


@router.post("/{id}/claim", dependencies=[_WITHHOLD])
def claim(id: UUID, request: Request, token: AgentToken, session: DbSession) -> RequestOut:
    _hear(session, token)
    result = requests.claim(session, id, token, withheld=_withheld(request))
    session.commit()
    return result


@router.post("/{id}/activity")
def activity(id: UUID, body: ActivityIn, token: AgentToken, session: DbSession) -> AgentActivityOut:
    _hear(session, token)
    result = requests.activity(session, id, token, body)
    session.commit()
    return result


@router.post("/{id}/answer")
def answer(id: UUID, body: AnswerIn, token: AgentToken, session: DbSession) -> AnswerOut:
    _hear(session, token)
    result = requests.answer(session, id, token, body)
    session.commit()
    return result


@router.post("/{id}/release")
def release(id: UUID, body: ReleaseIn, token: AgentToken, session: DbSession) -> StatusOut:
    _hear(session, token)
    result = requests.release(session, id, token, body)
    session.commit()
    return result


@router.get("/{id}/changes", dependencies=[_WITHHOLD], response_model=PanelChangesOut | ChangesOut)
@live(*WRITES)
def get_changes(id: UUID, request: Request, token: ReadToken, session: DbSession) -> ChangesOut:
    consistent_read(session)
    return changes.get(
        session, id, token, withheld=_withheld(request), panel=token.kind == "session"
    )


@router.post("/{id}/reply")
def reply(id: UUID, body: ReplyIn, token: SessionToken, session: DbSession) -> RequestOut:
    result = requests.reply(session, id, token, body)
    session.commit()
    return result


@router.post("/{id}/seen")
def seen(id: UUID, body: SeenIn, token: SessionToken, session: DbSession) -> RequestOut:
    result = requests.seen(session, id, token, body.answer_id)
    session.commit()
    return result


@router.post("/{id}/resend", status_code=201)
def resend(id: UUID, token: SessionToken, session: DbSession) -> RequestOut:
    result = requests.resend(session, id, token)
    session.commit()
    return result


class AgentUiConfigOut(settings.SettingsOut):
    public_url: str


@presentation_router.get("/config/agent-ui", dependencies=[_NO_DISCLOSURE])
@live(SETTINGS)
def presentation(_token: SessionToken, session: DbSession) -> AgentUiConfigOut:
    return AgentUiConfigOut(
        **settings.presentation(session).model_dump(),
        public_url=get_settings().public_url.rstrip("/"),
    )


@presentation_router.get(
    "/agent-ui/icon.svg",
    dependencies=[_NO_DISCLOSURE, Depends(require_read)],
    response_class=Response,
    responses={200: {"content": {"image/svg+xml": {"schema": {"type": "string"}}}}},
)
@not_live("file download")
def icon(_token: SessionToken, session: DbSession) -> Response:
    svg = settings.icon(session)
    if svg is None:
        raise HTTPException(404, "The Purser robot is in use")
    return Response(svg, media_type="image/svg+xml", headers=settings.SVG_HEADERS)
