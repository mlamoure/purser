"""The list of tags over REST (#1728, decision 510, DESIGN §4.9). Putting a
tag on a transaction is under ``/transactions``."""

import uuid
from dataclasses import asdict
from typing import Literal

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field

from purser import ledger, tags
from purser.admin import security
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, disclose
from purser.db import DbSession
from purser.live.topics import LEDGER, live
from purser.models import Tag

router = APIRouter(prefix="/tags", tags=["tags"])

TagColor = Literal["grey", "blue", "teal", "green", "olive", "amber", "rust", "pink"]
_COLOR_HELP = "one of eight names; each app has its own light and dark shade of it"
TAG_REFS_HELP = (
    "Each is a tag's id or its name in any case. A name no tag has is a 422 that names the "
    "nearest tags: create the tag first (POST /tags)."
)


class TagBrief(BaseModel):
    """A tag as a transaction or a split line carries it."""

    id: uuid.UUID
    name: str
    color: TagColor = Field(description=_COLOR_HELP)

    @classmethod
    def many(cls, found: list[Tag]) -> "list[TagBrief]":
        return [cls.model_validate(t, from_attributes=True) for t in found]

    @classmethod
    def of_one(cls, tag: Tag | None) -> "TagBrief | None":
        return None if tag is None else cls.model_validate(tag, from_attributes=True)


class TagOut(TagBrief):
    description: str | None
    count: int = Field(
        description="Transactions with this tag, on the transaction or on a line of it. Voided "
        "ones and scheduled ones that have not happened are not counted."
    )
    schedules: int = Field(
        description="scheduled transactions with this tag, on the schedule or on a split line of "
        "it; ended ones are not counted"
    )
    rules: int = Field(description="rules that add this tag; deleted ones are not counted")

    @classmethod
    def of(cls, tag: Tag, on: tags.Uses) -> "TagOut":
        return cls(
            id=tag.id,
            name=tag.name,
            color=tag.color,
            description=tag.description,
            count=on.transactions,
            schedules=on.schedules,
            rules=on.rules,
        )


class TagCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="unique without regard to case; a run of spaces becomes one")
    color: TagColor | None = Field(
        default=None, description=f"{_COLOR_HELP}; left out, the next one in order"
    )
    description: str | None = None


class TagUpdate(BaseModel):
    """Only the fields sent change."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    color: TagColor | None = None
    description: str | None = Field(default=None, description="null or empty removes it")


class TagMerge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    into: uuid.UUID = Field(description="the tag that stays")


class TagRemoved(BaseModel):
    transactions: int = Field(description="how many transactions the tag was on")
    schedules: int = Field(description="how many scheduled transactions had it")
    rules: int = Field(
        description="how many rules added it; on a delete, one that did nothing else went with it"
    )


def _handle(exc: ledger.LedgerError) -> HTTPException:
    code = 422
    if isinstance(exc, ledger.NotFoundError):
        code = 404
    elif isinstance(exc, tags.TagExistsError):
        code = 409
    return HTTPException(code, str(exc))


@router.get("", dependencies=[disclose(NOTHING)])
@live(LEDGER)
def list_tags(token: ReadToken, session: DbSession) -> list[TagOut]:
    """Every tag with what it is on, the most used on transactions first."""
    return [TagOut.of(tag, on) for tag, on in tags.listed(session)]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_tag(body: TagCreate, token: WriteToken, session: DbSession) -> TagOut:
    """Create a tag. 409 when another tag has the name."""
    try:
        tag = tags.create(
            session,
            name=body.name,
            color=body.color,
            description=body.description,
            token_id=token.id,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return TagOut.of(tag, tags.Uses())


@router.patch(
    "/{tag_id}",
    response_model=TagOut,
    responses={204: {"description": "Tag change saved by a write-only token."}},
)
def update_tag(
    tag_id: uuid.UUID, body: TagUpdate, token: WriteToken, session: DbSession
) -> TagOut | Response:
    """Rename, recolor or describe a tag. It keeps its transactions. 409 when
    another tag has the name."""
    try:
        tag = tags.update(
            session, tag_id, changes=body.model_dump(exclude_unset=True), token_id=token.id
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    if not security.can_read(token.scopes):
        return Response(status_code=204)
    return TagOut.of(tag, tags.uses(session, [tag.id]).get(tag.id, tags.Uses()))


@router.post(
    "/{tag_id}/merge",
    response_model=TagRemoved,
    responses={204: {"description": "Tag change saved by a write-only token."}},
)
def merge_tag(
    tag_id: uuid.UUID, body: TagMerge, token: WriteToken, session: DbSession
) -> TagRemoved | Response:
    """Merge a tag into another: every transaction, scheduled transaction and
    rule it is on takes the other, once, and it is deleted. Each
    transaction's History says so."""
    try:
        moved = tags.merge(session, tag_id, into_id=body.into, token_id=token.id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    if not security.can_read(token.scopes):
        return Response(status_code=204)
    return TagRemoved(**asdict(moved))


@router.delete(
    "/{tag_id}",
    response_model=TagRemoved,
    responses={204: {"description": "Tag change saved by a write-only token."}},
)
def delete_tag(tag_id: uuid.UUID, token: WriteToken, session: DbSession) -> TagRemoved | Response:
    """Delete a tag and take it off every transaction, scheduled transaction
    and rule. They stay, and each transaction's History says so; a rule that
    only added this tag is deleted with it."""
    try:
        lost = tags.remove(session, tag_id, token_id=token.id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    if not security.can_read(token.scopes):
        return Response(status_code=204)
    return TagRemoved(**asdict(lost))
