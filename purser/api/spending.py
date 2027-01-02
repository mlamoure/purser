"""Spending reports over REST (#819): the MCP ``spending_summary`` tool's
classic mode for the Purser UI's Spending page and Overview.

One calculation (``ledger.spending_summary``) answers both, so a route call
and a tool call with the same arguments report the same groups, the same
``grand_total`` and the same ``truncated``. Totals keep the category-leg
sign: expense categories read positive for spending, income categories
negative for money received (``category=income``).
"""

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from purser import ledger, tags
from purser.admin.auth import ReadToken
from purser.api.disclosure import Emits, disclose
from purser.api.posting_accounts import PostingAccountsQuery
from purser.api.tags import TagBrief
from purser.db import DbSession, consistent_read
from purser.decimals import PlainDecimal
from purser.live.topics import BUDGETS, LEDGER, SCHEDULES, live
from purser.models import Tag

router = APIRouter(prefix="/spending", tags=["spending"])

GroupBy = Literal["category", "payee", "month", "tag"]

SpendingTagQuery = Annotated[
    str | None,
    Query(
        description="A tag's id, or its name in any case: every figure is that tag's alone. A tag "
        "on a transaction covers all of it, and one on a split's line covers that line. 422 when "
        "no tag has the name."
    ),
]


def spending_tag(session: Session, ref: str | None) -> Tag | None:
    try:
        return tags.find(session, ref)
    except ledger.LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc


class SpendingGroupOut(BaseModel):
    key: str = Field(
        description="The group: a category path, a payee's name ('(none)' for rows "
        "without a payee), a month 'YYYY-MM' or a tag's id."
    )
    name: str = Field(
        description="What to show: the name of the category, the payee or the tag, or the month."
    )
    tag: TagBrief | None = Field(description="The tag (tag grouping only).")
    path: str | None = Field(
        description="The category path (category grouping only): pass it as `category` "
        "to drill into its sub-categories."
    )
    has_children: bool = Field(
        description="The category has sub-categories to drill into (false for a payee, "
        "a month, and the subtree's own root when it is a group of its own)."
    )
    total: PlainDecimal = Field(
        description="Positive for spending in expense categories; income categories "
        "read negative for money received."
    )
    share_pct: int | None = Field(
        description="Whole percent of `grand_total`, half up (0 for a negative total); null "
        "when `grand_total` is not positive."
    )
    transaction_count: int
    previous: PlainDecimal | None = Field(
        description="With previous_start/previous_end: the group's total in that period, zero "
        "when it had none. Null when unknown (that period has more groups than the 200 "
        "largest and this is not one of them), without a previous period, and for a month."
    )
    change: PlainDecimal | None = Field(
        description="`total` less `previous`; null when `previous` is."
    )


class SpendingNoTagOut(BaseModel):
    total: PlainDecimal = Field(description="What no tag covers.")
    share_pct: int | None = Field(description="Whole percent of `grand_total`, as a group's.")
    previous: PlainDecimal | None = Field(description="Its total in the previous period.")
    change: PlainDecimal | None


class SpendingOverlapOut(BaseModel):
    """Why the tags and `no_tag` add up to more than `grand_total`."""

    transaction_count: int = Field(
        description="Transactions with an amount that more than one tag covers, so it counts in "
        "the group of each."
    )
    most_tags: int = Field(description="The most groups one of those amounts is in, 2 or more.")
    total: PlainDecimal = Field(
        description="What they add beyond `grand_total`: every group's total and `no_tag`'s, less "
        "this, is `grand_total`."
    )


class BalanceAdjustmentsOut(BaseModel):
    """The balance-adjustments category (`expenses.reconciliation_adjustments`,
    decision 182) beside a spending figure: where a reconcile posts its
    difference and an import's balance-only lines go. It corrects the record
    of a balance, so it is never spending or income and never in the totals
    beside it; `total` is in the report's sign (positive: money out)."""

    category: str
    total: PlainDecimal
    transaction_count: int


class SpendingSummaryOut(BaseModel):
    group_by: GroupBy
    start: date | None
    end: date | None
    category: str | None
    rollup: bool
    groups: list[SpendingGroupOut] = Field(
        description="The largest groups first (months in date order), at most `limit`."
    )
    grand_total: PlainDecimal = Field(
        description="Every matching group's total, even when `groups` is truncated."
    )
    group_count: int = Field(description="How many groups match, before `limit`.")
    truncated: bool
    balance_adjustments: BalanceAdjustmentsOut | None = Field(
        default=None,
        description="Balance adjustments in the same dates and account scope, outside `groups` "
        "and `grand_total` (decision 182). Null when `category` cannot hold them, or names them "
        "itself (then they are the report).",
    )
    tag: TagBrief | None = Field(description="The tag every figure is limited to, when one is.")
    no_tag: SpendingNoTagOut | None = Field(
        description="Tag grouping only, and null with `tag`: the rest, which is in no group."
    )
    overlap: SpendingOverlapOut | None = Field(
        description="Tag grouping only; null when no amount is under two tags."
    )


@router.get("/summary", dependencies=[disclose(Emits(payee=True))])
@live(LEDGER, SCHEDULES, BUDGETS)
def spending_summary(
    token: ReadToken,
    session: DbSession,
    account_filters: PostingAccountsQuery,
    group_by: Annotated[GroupBy, Query()] = "category",
    start: Annotated[date | None, Query(description="First day counted.")] = None,
    end: Annotated[date | None, Query(description="Last day counted.")] = None,
    category: Annotated[
        str | None,
        Query(
            description="A category subtree, e.g. expenses.dining. Without it every "
            "expense category counts; category=income gives money received instead."
        ),
    ] = None,
    rollup: Annotated[
        bool,
        Query(
            description="Category grouping only: group by the subtree's direct children "
            "(top-level categories without `category`) instead of each category path."
        ),
    ] = False,
    limit: Annotated[int, Query(ge=1, le=ledger.SPENDING_GROUPS_MAX)] = 20,
    previous_start: Annotated[
        date | None,
        Query(
            description="With previous_end: the earlier period each category or payee's "
            "`previous` and `change` are from."
        ),
    ] = None,
    previous_end: Annotated[date | None, Query()] = None,
    tag: SpendingTagQuery = None,
) -> SpendingSummaryOut:
    """Spending grouped by category, payee, month or tag: the MCP
    ``spending_summary`` tool's answer (its classic mode) over REST, with
    the grand total over every matching row however many groups are listed.
    Each group carries its share of that total and, with a previous period,
    its change from it, as the spending chart read gives its categories.
    Income for the same dates is the same call with ``category=income``.
    Grouped by tag, an amount with two tags counts in each group: `no_tag`
    has the rest and `overlap` what was counted again."""
    if (previous_start is None) != (previous_end is None):
        raise HTTPException(422, "previous_start and previous_end go together")
    previous = None
    if previous_start is not None and previous_end is not None:
        if previous_end < previous_start:
            raise HTTPException(422, "previous_end must be >= previous_start")
        previous = (previous_start, previous_end)
    if previous is not None or group_by == "tag":
        consistent_read(session)
    wanted = spending_tag(session, tag)
    try:
        result = ledger.spending_summary(
            session,
            group_by=group_by,
            start=start,
            end=end,
            category_subtree=category,
            limit=limit,
            rollup=rollup,
            account_filters=account_filters,
            previous=previous,
            tag_id=wanted.id if wanted is not None else None,
        )
    except ledger.LedgerError as exc:  # a malformed category path (#214)
        raise HTTPException(422, str(exc)) from exc
    by_category = group_by == "category"
    labels = (
        ledger.category_labels(session, [g["key"] for g in result["groups"]]) if by_category else {}
    )
    groups = []
    for g in result["groups"]:
        label = labels.get(g["key"], {})
        of_tag = g.get("tag")
        groups.append(
            SpendingGroupOut(
                key=g["key"],
                name=of_tag.name if of_tag is not None else label.get("name", g["key"]),
                tag=TagBrief.of_one(of_tag),
                path=g["key"] if by_category else None,
                has_children=bool(label.get("has_children")) and g["key"] != category,
                total=g["total"],
                share_pct=g["share_pct"],
                transaction_count=g["transaction_count"],
                previous=g["previous"],
                change=g["change"],
            )
        )
    return SpendingSummaryOut(
        group_by=group_by,
        start=start,
        end=end,
        category=category,
        rollup=rollup,
        groups=groups,
        grand_total=result["grand_total"],
        group_count=result["group_count"],
        truncated=result["truncated"],
        balance_adjustments=result["balance_adjustments"],
        tag=TagBrief.of_one(wanted),
        no_tag=result["no_tag"],
        overlap=result["overlap"],
    )
