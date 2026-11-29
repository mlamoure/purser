"""The needs-attention read (issue #719, DESIGN §10, decision 148).

``needs_attention`` answers with the Dashboard card's picture in one call:
the groups in the card's order with its titles and exact counts, and every
item with a link into the admin UI and the decisions it accepts as
ready-made tool calls (``purser.attention``). Registered on import by
``purser.mcp.server``, like the other tool groups.
"""

import json
from typing import Annotated, Any, NotRequired, TypedDict

from mcp.types import CallToolResult
from sqlalchemy.orm import Session

from purser.attention import Action
from purser.mcp import presentation
from purser.mcp._registry import _run, audited_tool
from purser.privacy import Emits

# The structuredContent ceiling, in characters of compact JSON (what goes on
# the wire). Larger than the summary tools' 1,900 because every item carries
# its link and its ready-made calls, and one read stands in for
# list_suggestions per kind, list_unmatched and review_batch plus the calls
# an agent would otherwise compose. A typical answer (a few groups with an
# item or two) stays far below it; the ceiling binds when every group is
# busy, and then each group still gets its first item before any gets a
# second (decision 148).
BUDGET_CHARS = 6000
DEFAULT_LIMIT = 3

_ITEM = "groups[].items[]"


class AttentionMore(TypedDict):
    """The existing tool call that pages the rest of a group."""

    tool: str
    arguments: dict[str, Any]


class AttentionItem(TypedDict):
    id: str
    url: str
    actions: list[Action]
    # A suggestion: its one-line headline (accounts by name).
    headline: NotRequired[str]
    # A late bill or a transaction that needs review.
    payee: NotRequired[str]
    description: NotRequired[str]
    account: NotRequired[str | None]
    amount: NotRequired[str | None]
    date: NotRequired[str]
    aging_days: NotRequired[int]
    estimated: NotRequired[bool]
    paused: NotRequired[bool]
    reason: NotRequired[str]
    category: NotRequired[str | None]
    # Confirmed automatically.
    label: NotRequired[str]
    posted_date: NotRequired[str]
    posted_amount: NotRequired[str | None]
    variance: NotRequired[str | None]


class AttentionReviewAccount(TypedDict):
    id: str
    name: str
    count: int
    url: NotRequired[str]
    agent_pending: NotRequired[int]
    proposals_url: NotRequired[str]


class AttentionReasons(TypedDict):
    uncategorized: int
    reconciliation_adjustments: int


class AttentionGroup(TypedDict):
    key: str
    title: str
    count: int
    url: str
    items: list[AttentionItem]
    more: NotRequired[AttentionMore]
    # The review group only.
    by_reason: NotRequired[AttentionReasons]
    agent_pending: NotRequired[int]
    accounts: NotRequired[list[AttentionReviewAccount]]
    account_count: NotRequired[int]


class NeedsAttentionResult(TypedDict):
    total: int
    agent_pending: int
    groups: list[AttentionGroup]
    # An item `limit` would have listed was left out by the response budget.
    truncated: bool
    # Fields this answer withheld because the call asked (withhold; #437, #613).
    withheld: NotRequired[list[str]]


def size(payload: dict[str, Any]) -> int:
    """Characters of compact JSON: what the payload costs on the wire."""
    return len(json.dumps(payload, separators=(",", ":")))


def fit_groups(
    groups: list[dict[str, Any]], base: dict[str, Any], *, budget: int = BUDGET_CHARS
) -> dict[str, Any]:
    """Fit the groups' items to ``budget`` characters of JSON, a round at a
    time: every group's first item, then every group's second, and so on,
    so a long group never crowds the others out. The round in which an item
    first does not fit is the last: its other groups still try theirs, and
    then the fit stops, so no group lists two more items than another that
    has more to show. Within a group the listed items are always its first
    ones; counts stay exact. ``truncated`` when any was left out."""
    pools = [g["items"] for g in groups]
    kept: list[list[dict[str, Any]]] = [[] for _ in groups]

    def build() -> dict[str, Any]:
        return {
            **base,
            "groups": [{**g, "items": kept[i]} for i, g in enumerate(groups)],
            "truncated": True,  # measured at its longest
        }

    full = False
    for round_ in range(max((len(p) for p in pools), default=0)):
        for i, pool in enumerate(pools):
            if round_ >= len(pool) or len(kept[i]) < round_:
                continue  # exhausted, or it missed an earlier round
            kept[i].append(pool[round_])
            if size(build()) > budget:
                kept[i].pop()
                full = True
        if full:
            break
    fitted = build()
    fitted["truncated"] = any(len(kept[i]) < len(pool) for i, pool in enumerate(pools))
    for i, group in enumerate(fitted["groups"]):
        listed = len(kept[i])
        more = group.get("more")
        if listed >= group["count"]:
            group.pop("more", None)
        elif more is not None and "offset" in more["arguments"]:
            group["more"] = {**more, "arguments": {**more["arguments"], "offset": listed}}
    return fitted


def headline(picture: dict[str, Any]) -> str:
    """One sentence of counts and fixed titles (never a payee or amount)."""
    waiting = [g for g in picture["groups"] if g["key"] != "auto_confirmed"]
    parts = [f"{g['title']} {g['count']}" for g in waiting if g["count"]]
    total = picture["total"]
    if total:
        text = f"{total} item{'' if total == 1 else 's'} need{'s' if total == 1 else ''} attention"
        text += f": {'; '.join(parts)}." if parts else "."
    else:
        text = "All clear: nothing needs a decision."
    if picture["agent_pending"]:
        n = picture["agent_pending"]
        text += f" {n} agent proposal{'' if n == 1 else 's'} pending."
    confirmed = next((g for g in picture["groups"] if g["key"] == "auto_confirmed"), None)
    if confirmed:
        text += f" {confirmed['count']} confirmed automatically in the last 7 days."
    return text


@audited_tool(
    kind="read",
    entity="suggestion",
    scope="read",
    meta=presentation.widget_meta("attention"),
    emits=Emits(
        payee=True,
        narrative=True,
        rule_text=True,
        description=(f"{_ITEM}.description", f"{_ITEM}.label"),
        amount=(f"{_ITEM}.amount", f"{_ITEM}.posted_amount", f"{_ITEM}.variance"),
        # Fixed words and ready-made calls: never value-scrubbed, so a payee
        # named like a label or an argument ("Skip", "match") cannot rewrite
        # them, and the calls stay executable under any withhold.
        skip=(
            "groups[].key",
            "groups[].title",
            "groups[].more",
            f"{_ITEM}.actions",
            f"{_ITEM}.reason",
        ),
    ),
)
async def needs_attention(
    account: str | None = None, kind: str | None = None, limit: int = DEFAULT_LIMIT
) -> Annotated[CallToolResult, NeedsAttentionResult]:
    """Everything that waits for the person's decision, in one read: the
    Dashboard's "Needs attention" card as data, with a link and the allowed
    actions on every item. Use it to show someone what to decide (in a
    messaging app, one message per item with its actions as buttons).

    groups, in the card's order and with its titles (only those with
    something in them): late_bills ("Scheduled transactions not seen":
    expected rows past their date with no bank row yet; check the account
    before acting), then the suggestions inbox by kind (match, price_change,
    transfer_pair, split, schedule, transfer_link, trade_rule; a kind added
    later follows, with no actions), auto_confirmed (what schedules' rules
    confirmed in the last 7 days: nothing to decide), review ("Transactions
    that need review": by_reason, agent_pending, the accounts with their
    register links, and the rows newest first). Each group has its exact count, its first items (at
    most limit, 1 to 10, default 3, fitted to the response budget; truncated
    when the budget left one out) and more: the existing call that lists the
    rest (list_suggestions with sort=oldest and offset; list_unmatched,
    keeping rows with aging_days > 0 and no has_proposed_match; review_batch).
    total counts what waits for a decision (late bills, suggestions, review).

    Every item has url (opens the admin UI on that item; ids only) and
    actions: [{label, tool, arguments, needs?}]. Each action is a complete
    call of the named tool: call it with arguments as given, adding a value
    for every name in needs (a category path for update_transaction, the bank
    row's id as posted_id for match). Labels are fixed words (the admin UI's
    buttons) and never carry a payee, description or amount, so use them as
    button text. A decision missing from actions (editing a draft first,
    activating a draft rule, undo) is made through url.

    account (id or path) narrows every group to one account; kind keeps one
    group (late_bills, review, auto_confirmed or a suggestion kind)."""

    def op(session: Session) -> CallToolResult:
        from purser import attention

        picture = attention.picture(session, account_ref=account, kind=kind, limit=limit)
        base = {"total": picture["total"], "agent_pending": picture["agent_pending"]}
        payload = fit_groups(picture["groups"], base)
        return presentation.three_tier(headline(picture), payload, widget="attention")

    return await _run(op)


class AttentionDetail(TypedDict):
    id: str
    headline: NotRequired[str]
    payee: NotRequired[str]
    description: NotRequired[str]
    amount: NotRequired[str | None]
    label: NotRequired[str]
    posted_amount: NotRequired[str | None]
    variance: NotRequired[str | None]


class AttentionDetailsResult(TypedDict):
    items: list[AttentionDetail]
    withheld: NotRequired[list[str]]


@audited_tool(
    kind="read",
    entity="suggestion",
    scope="read",
    # For the attention widget only (MCP Apps tool visibility): a host that
    # implements it neither lists this tool to the model nor lets the model
    # call it. Visibility is the host's to enforce, not a server boundary:
    # the server cannot tell a widget's call from the model's, so this is an
    # ordinary read-scope tool, audited and disclosed like any other.
    meta={"ui": {"visibility": ["app"]}},
    emits=Emits(
        payee=True,
        narrative=True,
        rule_text=True,
        description=("items[].description", "items[].label"),
        amount=("items[].amount", "items[].posted_amount", "items[].variance"),
    ),
)
async def attention_details(
    ids: list[str], account: str | None = None
) -> Annotated[CallToolResult, AttentionDetailsResult]:
    """For the needs_attention widget: the payees, descriptions, amounts and
    headlines of the items ids names (at most 50), so the widget can draw
    them for the person when needs_attention was called with withhold.
    Declared app-only (_meta.ui.visibility ["app"]): MCP Apps hosts keep it
    from the model. An agent has no use for it; call needs_attention
    instead. An id that is no current item is left out."""

    def op(session: Session) -> CallToolResult:
        from purser import attention

        items = attention.details(session, ids, account_ref=account)
        return presentation.three_tier(
            f"Details of {len(items)} item{'' if len(items) == 1 else 's'}.", {"items": items}
        )

    return await _run(op)
