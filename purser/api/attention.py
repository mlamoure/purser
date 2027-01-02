"""Needs attention: the counts behind the web app's Needs attention page and
the number on its link (issue #750, DESIGN §10, decision 154).

``purser.attention`` owns the types and levels; this route reads its counts.
The items themselves are read where they live (``/suggestions``,
``/matching/unmatched``, ``/matching/auto-confirmed``, the review reads) and,
for an agent, through MCP ``needs_attention``.
"""

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from purser import attention, ledger, transfer_alerts
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.db import DbSession, consistent_read
from purser.ledger import LedgerError, NotFoundError
from purser.live.topics import BUDGETS, FEEDS, FINANCE, SETTINGS, live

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
        description="late_bills · unmatched_entries · late_transfers · "
        "reconciliation_adjustments · "
        "sign_changes · bank_connections · rules_to_closed_accounts · payment_variations · "
        "possible_transfers · split_entries · uncategorized · recommended_schedules · "
        "schedule_changes · category_rules · uncategorized_other · stale_prices · "
        "confirmed_automatically, "
        "or a suggestion "
        "kind added later (its own type at level decide, titled from the kind)"
    )
    title: str
    help: str = Field(description="the type's explanation")
    short_help: str | None = Field(default=None, description="the words beside the type's heading")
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
        "confirmed_automatically. review is no type's: it showed both review reasons, "
        "so attention=review opens the page unfiltered (with an account it forwards to "
        "that register)."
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


class LateTransfersOut(BaseModel):
    items: list[transfer_alerts.LateTransfer]
    total: int


@router.get(
    "/late-transfers",
    dependencies=[disclose(Emits(payee=True, amount=("items[].amount", "items[].headline")))],
)
@live(*FINANCE, FEEDS, SETTINGS)
def late_transfers(
    token: ReadToken,
    session: DbSession,
    account: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> LateTransfersOut:
    """Transfers waiting past their account's reminder setting, oldest first."""
    consistent_read(session)
    try:
        account_id = ledger.resolve_account(session, account).id if account else None
        items = transfer_alerts.late_items(session, account_id)
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return LateTransfersOut(items=items[offset : offset + limit], total=len(items))


@router.get("/summary", dependencies=[disclose(NOTHING)])
@live(*FINANCE, BUDGETS, FEEDS, SETTINGS)
def attention_summary(
    token: ReadToken, session: DbSession, account: str | None = None
) -> AttentionSummaryOut:
    """How much needs attention, by type and level: counts only, no items,
    cheap enough to read on every page. `counted` adds the problem types
    (late bills, reconciliation adjustments, bank sign changes, bank
    connections, rules to closed accounts) and the decide types (payment
    variations, possible transfers, split entries to match — the accounts
    with a combination the evidence supports, whose items `GET /merges`
    lists — uncategorized transactions dated within the window, a
    suggestion kind added later); recommendations and what was confirmed
    automatically report their own counts and never add to it. A pending
    row an API token wrote is no type: it is a pending row like any other.
    Every type carries its title and help line, so a client shows the same
    words as MCP needs_attention. `account` (id or path) narrows every count
    to one account."""
    try:
        return AttentionSummaryOut.model_validate(attention.summary(session, account_ref=account))
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


class DismissIn(BaseModel):
    kind: Literal["uncategorized_other", "recommended_schedules", "category_rules"] = Field(
        description="the recommendation: uncategorized_other (Other uncategorized "
        "transactions), or a Recommendations type of suggestion cards, recommended_schedules "
        "or category_rules (one card is snoozed or rejected with POST /suggestions/{id}/decide)"
    )
    decision: Literal["snooze", "never", "restore", "reject"] = Field(
        description="uncategorized_other: snooze hides it for 30 days · never: do not show it "
        "again · restore: show it again. recommended_schedules and category_rules: reject "
        "rejects every open card of the type, exactly and for good, as rejecting each card "
        "does (remembered, never suggested again, no undo)"
    )
    confirm_count: int | None = Field(
        default=None,
        ge=0,
        description="reject: the number of open cards of the type you read (the type's count "
        "in GET /attention/summary, with the same account); refused with the current number "
        "when it differs, so a card filed since is never dismissed unseen",
    )
    account: str | None = Field(
        default=None,
        description="reject: only the cards on this account (id or path, either side), as "
        "the summary's account narrows the count",
    )


class DismissOut(BaseModel):
    kind: str
    hidden: bool | None = Field(
        default=None, description="uncategorized_other: whether it is hidden now"
    )
    until: str | None = Field(
        default=None,
        description="uncategorized_other snooze: the day it shows again; null otherwise",
    )
    dismissed: int | None = Field(default=None, description="reject: how many cards were rejected")


@router.post("/dismiss", response_model_exclude_unset=True)
def dismiss(body: DismissIn, token: WriteToken, session: DbSession) -> DismissOut:
    """Dismiss a recommendation (write scope). Other uncategorized
    transactions (#796): hide it for 30 days or for good, or show it again;
    only the recommendation goes, the count stays in GET
    /transactions/review-summary (`uncategorized_other`); answers `hidden`
    and `until`. Recommended scheduled transactions and Category rules
    (#1192): `reject` with `confirm_count` rejects every open card of the
    type (snoozed ones left alone), exactly and for good, one audit row and
    event each, as rejecting each card does: nothing suggests them again and
    there is no undo; answers `dismissed`. The Problems and To decide types
    are not dismissed."""
    from purser import appsettings

    try:
        out = attention.dismiss(
            session,
            type_key=body.kind,
            decision=body.decision,
            token=token,
            confirm_count=body.confirm_count,
            account_ref=body.account,
        )
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    session.commit()
    appsettings.invalidate()
    return DismissOut(**out)
