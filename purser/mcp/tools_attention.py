"""The needs-attention read (issues #719 and #750, DESIGN §10, decisions 148
and 154).

``needs_attention`` answers with everything that waits for the person in one
call: the types in order, each with its level, title, help line and exact
counts, and every item with a link into the Purser UI and the decisions it
accepts as ready-made tool calls (``purser.attention``, which owns the types
and levels). Registered on import by ``purser.mcp.server``, like the other
tool groups.
"""

import json
from typing import Annotated, Any, NotRequired, TypedDict

from mcp.types import CallToolResult
from sqlalchemy.orm import Session

from purser import attention
from purser.attention import Action
from purser.mcp import presentation
from purser.mcp._registry import _run, audited_tool
from purser.privacy import NOTHING, Emits

# The structuredContent ceiling, in characters of compact JSON (what goes on
# the wire). Larger than the summary tools' 1,900 because every item carries
# its link and its ready-made calls, and one read stands in for
# list_suggestions per kind, list_unmatched and review_batch plus the calls
# an agent would otherwise compose. A typical answer (a few types with an
# item or two) stays far below it; the ceiling binds when every type is
# busy, and then each type still gets its first item before any gets a
# second (decision 148). Sized for that (#750, decision 154): with all nine
# types busy, the fixed part (each type's title, help, level, counts, link,
# paging call, and three review account lists) is about 4,750 characters
# and the first items of the eight types that list items about 5,200 (a
# suggestion with four actions is about 900; agent proposals list none), so
# 12,000 lets every type show its first item with room for
# longer public URLs, payees and headlines; tests pin it on that world.
# With eleven types busy (sign changes, #638, and bank connections, #688,
# decision 179) the first round is about 12,200 characters even with the
# bank items carrying no message (measured on the busiest test world), so
# the budget was 13,000. With twelve (Other uncategorized transactions,
# #796: one item with its link and two actions, about 870 characters as a
# group) the first round measures about 13,200, so the budget is 14,000.
BUDGET_CHARS = 14000
DEFAULT_LIMIT = 3

_ITEM = "groups[].items[]"


class AttentionMore(TypedDict):
    """The existing tool call that pages the rest of a type."""

    tool: str
    arguments: dict[str, Any]


class AttentionSplitEntry(TypedDict):
    """A split entry waiting for its account's bank row (#1042)."""

    transaction_id: str
    line: int
    date: str
    amount: NotRequired[str | None]
    waiting_days: int


class AttentionBankRow(TypedDict):
    """A bank row that could settle waiting split entries (#1042)."""

    transaction_id: str
    date: str
    amount: NotRequired[str | None]


class AttentionItem(TypedDict):
    id: str
    url: str
    actions: list[Action]
    # A suggestion: its kind and its one-line headline (accounts by name).
    kind: NotRequired[str]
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
    # A sign change (#638): the mirrored pairs' dates and signs (before, now;
    # no amounts), how many rows came back and how many were skipped, what
    # to do, and the account's feed settings.
    pairs: NotRequired[list[dict[str, str]]]
    rows: NotRequired[int]
    skipped: NotRequired[int]
    advice: NotRequired[str]
    settings_url: NotRequired[str]
    # A bank login that needs the person (#688): its institution, provider
    # (simplefin or plaid), issue code, and what the person does
    # (action: simplefin_bridge, repair or link_again).
    # Its id is an
    # opaque reference, never a connection's or the provider's own id.
    institution: NotRequired[str | None]
    provider: NotRequired[str]
    code: NotRequired[str | None]
    action: NotRequired[str]
    # Split entries to merge (#1042): one account's waiting entries and the
    # bank rows that could settle them, never paired; ``undone`` counts the
    # merges the bank's change of a pending row took back this week.
    entries: NotRequired[list[AttentionSplitEntry]]
    bank_rows: NotRequired[list[AttentionBankRow]]
    undone: NotRequired[int]
    # Other uncategorized transactions (#796): its one item counts the rows
    # (rows, above), their first and last dates and the search that lists them.
    oldest_date: NotRequired[str]
    newest_date: NotRequired[str]
    q: NotRequired[str]
    # A rule whose target account is closed (#1105): the rule's condition
    # and the warning to show; ``account`` is the closed account's path.
    rule: NotRequired[str]
    message: NotRequired[str]


class AttentionAccount(TypedDict):
    id: str
    name: str
    count: int
    url: str


class AttentionLevel(TypedDict):
    key: str
    title: str
    help: str
    count: int
    counted: int


class AttentionGroup(TypedDict):
    key: str
    title: str
    help: str
    level: str
    count: int
    counted: int
    url: str
    items: list[AttentionItem]
    more: NotRequired[AttentionMore]
    # A type of suggestions: its kinds, in order, with each one's count.
    kinds: NotRequired[dict[str, int]]
    # Uncategorized transactions: the window, in days, of what it counts.
    days: NotRequired[int]
    # The review types and agent proposals: accounts with their register links.
    accounts: NotRequired[list[AttentionAccount]]
    account_count: NotRequired[int]


class NeedsAttentionResult(TypedDict):
    total: int
    levels: list[AttentionLevel]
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
    ones; counts stay exact, and ``more`` pages on from the last listed
    item. ``truncated`` when any was left out."""
    from purser.attention import suggestion_more

    pools = [g["items"] for g in groups]
    kept: list[list[dict[str, Any]]] = [[] for _ in groups]

    def fitted_group(i: int) -> dict[str, Any]:
        """Group ``i`` with its kept items and the ``more`` that pages on
        from them (none when every item is listed), so what is measured is
        exactly what is sent."""
        group = {**groups[i], "items": kept[i]}
        more = group.get("more")
        if len(kept[i]) >= group["count"]:
            group.pop("more", None)
        elif "kinds" in group:
            account = (more or {}).get("arguments", {}).get("account")
            paged = suggestion_more(group["kinds"], kept[i], account)
            if paged is None:
                group.pop("more", None)
            else:
                group["more"] = paged
        elif more is not None and "offset" in more["arguments"]:
            # A review type pages on from its last kept row.
            group["more"] = {**more, "arguments": {**more["arguments"], "offset": len(kept[i])}}
        return group

    def build() -> dict[str, Any]:
        return {
            **base,
            "groups": [fitted_group(i) for i in range(len(groups))],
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
    return fitted


def _part(group: dict[str, Any]) -> str:
    """One type in the headline: its title and count; uncategorized says
    how many are recent when not all are."""
    if group["key"] == "uncategorized" and group["counted"] != group["count"]:
        return (
            f"{group['title']} {group['counted']} in the last {group['days']} days "
            f"({group['count']} in all)"
        )
    if group["key"] == "uncategorized_other" and group["items"]:
        # One recommendation about many rows: say the rows.
        return f"{group['title']} {group['items'][0]['rows']}"
    return f"{group['title']} {group['count']}"


def _total(picture: dict[str, Any]) -> str:
    """The whole picture's count: "8 items need attention (3 problems, 5 to
    decide)", or nothing when nothing counts."""
    total = picture["total"]
    if not total:
        return ""
    levels = {level["key"]: level["counted"] for level in picture["levels"]}
    split = []
    if levels.get("problem"):
        n = levels["problem"]
        split.append(f"{n} problem{'' if n == 1 else 's'}")
    if levels.get("decide"):
        split.append(f"{levels['decide']} to decide")
    text = f"{total} item{'' if total == 1 else 's'} need{'s' if total == 1 else ''} attention"
    return text + (f" ({', '.join(split)})" if split else "")


def _level_words(key: str) -> str:
    """How a narrowed headline names a type's level: its title in lower
    case ("to decide"), and "not counted" for a level that never counts."""
    level = next((lv for lv in attention.LEVELS if lv.key == key), None)
    if level is None:
        return key
    return level.title.lower() + ("" if level.counted else ", not counted")


def _narrowed(picture: dict[str, Any], kind: str, title: str) -> str:
    """The headline of a call that kept one type: that type first, with its
    level and counts, then the whole picture as context, said as such."""
    group = next((g for g in picture["groups"] if g["key"] == kind), None)
    if group is None:
        lead = f"{title}: none."
    else:
        count = group["count"]
        if group["key"] == "uncategorized" and group["counted"] != count:
            numbers = f"{count}, {group['counted']} of them in the last {group['days']} days"
        elif group["key"] == "confirmed_automatically":
            numbers = f"{count} in the last 7 days"
        elif group["key"] == "uncategorized_other" and group["items"]:
            numbers = f"{group['items'][0]['rows']} transactions"
        else:
            numbers = str(count)
        lead = f"{group['title']} ({_level_words(group['level'])}): {numbers}."
    total = _total(picture)
    return f"{lead} Everything together: {total or 'nothing needs a decision'}."


def headline(picture: dict[str, Any], *, kind: str | None = None, title: str | None = None) -> str:
    """One sentence of counts and fixed titles (never a payee or amount):
    what counts toward ``total`` first, then recommendations and what was
    done automatically, which never count. When the call kept one type
    (``kind``, titled ``title``), that type leads and the whole picture
    follows as "Everything together: ...", since ``total`` and ``levels``
    always cover every type."""
    if kind is not None:
        return _narrowed(picture, kind, title or kind)
    groups = picture["groups"]
    waiting = [g for g in groups if g["level"] in ("problem", "decide")]
    parts = "; ".join(_part(g) for g in waiting)
    total = _total(picture)
    if total:
        text = f"{total}: {parts}." if parts else f"{total}."
    elif parts:
        text = f"Nothing counted needs a decision: {parts}."
    else:
        text = "All clear: nothing needs a decision."
    recommended = [g for g in groups if g["level"] == "recommended"]
    if recommended:
        level_title = next(lv.title for lv in attention.LEVELS if lv.key == "recommended")
        text += f" {level_title}: {'; '.join(_part(g) for g in recommended)}."
    for group in (g for g in groups if g["level"] == "done"):
        if group["key"] == "confirmed_automatically":
            text += f" {group['count']} confirmed automatically in the last 7 days."
        else:
            text += f" {_part(group)}."
    return text


# Plaid ships switched off (#1030): bank_connections below names no Plaid
# action; restore the Plaid wording (git history) when Plaid is released.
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
        amount=(
            f"{_ITEM}.amount",
            f"{_ITEM}.posted_amount",
            f"{_ITEM}.variance",
            f"{_ITEM}.entries[].amount",
            f"{_ITEM}.bank_rows[].amount",
        ),
        # Fixed words and ready-made calls: never value-scrubbed, so a payee
        # named like a label or an argument ("Skip", "match") cannot rewrite
        # them, and the calls stay executable under any withhold.
        skip=(
            "levels",
            "groups[].key",
            "groups[].title",
            "groups[].help",
            "groups[].level",
            "groups[].kinds",
            "groups[].more",
            f"{_ITEM}.actions",
            f"{_ITEM}.reason",
            f"{_ITEM}.kind",
            f"{_ITEM}.advice",
            f"{_ITEM}.pairs",
            f"{_ITEM}.provider",
            f"{_ITEM}.code",
            f"{_ITEM}.action",
            f"{_ITEM}.q",
        ),
    ),
)
async def needs_attention(
    account: str | None = None, kind: str | None = None, limit: int = DEFAULT_LIMIT
) -> Annotated[CallToolResult, NeedsAttentionResult]:
    """Everything that waits for the person, in one read: the web app's
    Needs attention page as data, with a link and the allowed actions on
    every item. Use it to show someone what to decide (in a messaging app,
    one message per item with its actions as buttons).

    groups: one per type with something in it, in this order, each with
    level, title and help. Problems (level problem): late_bills (expected
    rows past their date with no bank row yet, a purchase entered by hand
    after the fact only 7 days past it; check the account before acting),
    reconciliation_adjustments, sign_changes (sign_change: the bank re-sent
    rows with the opposite sign, so it may have changed how it signs
    amounts; the item carries pairs, advice and the account's settings_url;
    tell the person, never change a setting yourself; Acknowledge once they
    have seen it), bank_connections (a bank login that needs the person: its
    institution, provider, code and action: simplefin_bridge, sign
    in again at SimpleFIN Bridge; another action, as a provider reports it;
    code con.access, with no institution: SimpleFIN Bridge refused Purser's
    own access, renew it there; no actions: tell the person, never ask for a
    bank password),
    rules_to_closed_accounts (an active rule whose target account is closed,
    so it files nothing: rule, account and message; no actions: the person
    reopens the account or changes the rule). To decide
    (decide):
    payment_variations (suggestion kind match),
    possible_transfers (transfer_pair, then split_backing: a row that may be
    the other side of a split's account line), uncategorized (bank rows with no
    category), agent_proposals (an agent's pending rows: no items, its
    accounts link to each register's pending rows), then any suggestion kind
    added later (its own type, no actions). Recommendations (recommended,
    optional): recommended_schedules (schedule), category_rules (split, then
    transfer_link, then trade_rule), uncategorized_other (rows with no
    category that need no review, such as imported history: count 1, one
    item with rows, oldest_date, newest_date and q, the search_transactions
    q that lists them; categorize them with update_transaction or a rule;
    its actions, Snooze 30d and Don't show this again, are
    dismiss_recommendation calls, for when the person says so). Done for
    you (done):
    confirmed_automatically (what schedules' rules confirmed and the rows the
    import matched to a split entry in the last 7 days; nothing to decide —
    unmerge undoes a split_backing item's merge). split_entries (decide):
    per account, split entries waiting for its bank row and the rows that
    could settle them, never paired; Merge needs the entries and rows the
    person chooses (merge_split_entries), Keep (an entry waiting over 21
    days) keep_split_entries.

    total counts the problem and decide types: what the web app shows on
    its Needs attention link. Uncategorized adds only its rows dated within
    its window (days, the attention_uncategorized_days setting): its count
    is every row, counted the recent ones. Every group has count and counted
    (what it adds to total; 0 for recommended and done); levels sums them
    per level, each with its title and help line. The review types and
    agent_proposals carry accounts (with their register links).

    Each group lists its first items (at most limit, 1 to 10, default 3,
    fitted to the response budget; truncated when the budget left one out):
    a type of several suggestion kinds lists its kinds in order (kinds:
    each kind's count), each oldest first, and every suggestion item names
    its kind. more is the existing call that lists the rest: list_suggestions
    with sort=oldest and offset for the first kind with items left (page on
    with offset; then call it for each later kind in kinds with offset 0),
    list_unmatched (keep rows with late and no has_proposed_match),
    review_batch with the type's reason and offset (page on with offset, 25
    a call).

    Every item has url (opens Purser on that item; ids only) and
    actions: [{label, tool, arguments, needs?}]. Each action is a complete
    call of the named tool: call it with arguments as given, adding a value
    for every name in needs (a category path for update_transaction, the bank
    row's id as posted_id for match). Labels are fixed words (the Purser UI's
    buttons) and never carry a payee, description or amount, so use them as
    button text. A decision missing from actions (editing a draft first,
    activating a draft rule, undo) is made through url.

    account (id or path) narrows every type to one account; kind keeps one
    type (a type key above; an old group key such as match is read as the
    type it became, and review, which became three, is refused). total and
    levels always cover every type (of the account, when given), whatever
    kind keeps; with kind the headline
    leads with that type and its counts, then says the whole picture as
    "Everything together: ..."."""

    def op(session: Session) -> CallToolResult:
        picture = attention.picture(session, account_ref=account, kind=kind, limit=limit)
        base = {"total": picture["total"], "levels": picture["levels"]}
        payload = fit_groups(picture["groups"], base)
        kept = picture["kind"]  # kind as given, an old group key resolved
        title = attention.type_title(kept) if kept is not None else None
        text = headline(picture, kind=kept, title=title)
        return presentation.three_tier(text, payload, widget="attention")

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


@audited_tool(kind="write", entity="config", scope="write", emits=NOTHING)
async def dismiss_recommendation(
    decision: str, kind: str = attention.UNCATEGORIZED_OTHER
) -> dict[str, Any]:
    """Hide a recommendation that is not a suggestion (write scope): kind
    uncategorized_other, Other uncategorized transactions, is the only one.
    decision (required): snooze hides it for 30 days, never until restored,
    restore shows it again. Only the recommendation goes: the count stays in describe's
    review.uncategorized_other. Suggestions are snoozed or rejected with
    decide_suggestion. Offer it only when the person says so (its
    needs_attention item carries both as actions)."""

    def op(session: Session) -> dict[str, Any]:
        from purser.mcp._registry import _principal, _token_row

        return attention.dismiss(
            session,
            type_key=kind,
            decision=decision,
            actor_token_id=_token_row(session, _principal()).id,
        )

    out = await _run(op)
    from purser import appsettings

    appsettings.invalidate()
    return out
