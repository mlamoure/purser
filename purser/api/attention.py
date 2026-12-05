"""Needs attention: the counts behind the web app's Needs attention page and
the number on its link (issue #750, DESIGN §10, decision 154).

``purser.attention`` owns the types and levels; this route reads its counts.
The items themselves are read where they live (``/suggestions``,
``/matching/unmatched``, ``/matching/auto-confirmed``, the review reads) and,
for an agent, through MCP ``needs_attention``.
"""

from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from purser import attention
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, disclose
from purser.db import DbSession
from purser.ledger import LedgerError, NotFoundError

# Not a path the web app uses as a page: a browser loading a REST path
# directly reaches the route, not the app (the page is /needs-attention).
router = APIRouter(prefix="/attention", tags=["attention"])

Level = Literal["problem", "decide", "recommended", "done"]


class AttentionLevelOut(BaseModel):
    key: Level
    title: str = Field(description="Problems · To decide · Recommendations · Done for you")
    help: str = Field(description="one short line: what the level means for the person")
    count: int = Field(description="every item of the level's types")
    counted: int = Field(description="what the level adds to counted: 0 for recommended and done")


class AttentionKindOut(BaseModel):
    kind: str = Field(description="a suggestion kind (GET /suggestions?kind=)")
    count: int = Field(description="its open suggestions (as GET /suggestions/counts)")


class AttentionTypeOut(BaseModel):
    key: str = Field(
        description="late_bills · reconciliation_adjustments · payment_variations · "
        "possible_transfers · uncategorized · agent_proposals · recommended_schedules · "
        "category_rules · confirmed_automatically, or a suggestion kind added later "
        "(its own type at level decide, titled from the kind)"
    )
    title: str
    help: str = Field(description="one short line: what the type holds")
    level: Level
    count: int = Field(description="every item of the type")
    counted: int = Field(
        description="what the type adds to counted: 0 for recommended and done; for "
        "uncategorized, its rows dated within the last uncategorized_days days; "
        "otherwise count"
    )
    kinds: list[AttentionKindOut] = Field(
        description="the suggestion kinds the type holds, in the order its cards are "
        "listed (each oldest first; page each with GET /suggestions?kind=&sort=oldest), "
        "with each kind's count; empty for a type that holds no suggestions. A suggestion "
        "kind added later is its own type and lists itself."
    )
    legacy_keys: list[str] = Field(
        description="the keys of links issued by earlier answers (/?attention=<old key>, "
        "before Needs attention had types) that open this type: e.g. match for "
        "payment_variations, auto_confirmed for "
        "confirmed_automatically. review is no type's: it showed both review reasons "
        "and the agent proposals, so attention=review opens the page unfiltered (with "
        "an account it forwards to that register)."
    )


class AttentionSummaryOut(BaseModel):
    counted: int = Field(
        description="what needs attention: the problem and decide types, uncategorized "
        "limited to its window. The number on the web app's Needs attention link, the "
        "Needs attention card's header on the Overview and MCP needs_attention's total."
    )
    uncategorized_days: int = Field(
        description="the window (attention_uncategorized_days): an uncategorized row "
        "counts when its transaction date is today or one of this many days before "
        "it (the household time zone's calendar)"
    )
    levels: list[AttentionLevelOut] = Field(description="every level, in order")
    types: list[AttentionTypeOut] = Field(description="every type, in order, zero counts included")


@router.get("/summary", dependencies=[disclose(NOTHING)])
def attention_summary(
    token: ReadToken, session: DbSession, account: str | None = None
) -> AttentionSummaryOut:
    """How much needs attention, by type and level: counts only, no items,
    cheap enough to read on every page. `counted` adds the problem types
    (late bills, reconciliation adjustments) and the decide types (payment
    variations, possible transfers, uncategorized transactions dated within
    the window, agent proposals, a suggestion kind added later);
    recommendations and what was confirmed automatically report their own
    counts and never add to it. Every type carries its title and help line,
    so a client shows the same words as MCP needs_attention. `account` (id or
    path) narrows every count to one account."""
    try:
        return AttentionSummaryOut.model_validate(attention.summary(session, account_ref=account))
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


class DismissIn(BaseModel):
    kind: Literal["uncategorized_other"] = Field(
        description="the recommendation: Other uncategorized transactions (a suggestion is "
        "snoozed or rejected with POST /suggestions/{id}/decide)"
    )
    decision: Literal["snooze", "never", "restore"] = Field(
        description="snooze: hide it for 30 days · never: do not show it again · restore: "
        "show it again"
    )


class DismissOut(BaseModel):
    kind: str
    hidden: bool
    until: str | None = Field(description="snooze: the day it shows again; null otherwise")


@router.post("/dismiss")
def dismiss(body: DismissIn, token: WriteToken, session: DbSession) -> DismissOut:
    """Hide the Other uncategorized transactions recommendation (#796) for
    30 days or for good, or show it again (write scope). Only the
    recommendation goes: the count stays in GET /transactions/review-summary
    (`uncategorized_other`)."""
    from purser import appsettings

    try:
        out = attention.dismiss(
            session, type_key=body.kind, decision=body.decision, actor_token_id=token.id
        )
    except LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    session.commit()
    appsettings.invalidate()
    return DismissOut(**out)
