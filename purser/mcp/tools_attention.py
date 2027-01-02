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
import uuid
from typing import Annotated, Any, Literal, NotRequired, TypedDict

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
# suggestion with four actions is about 900; one type then listed none), so
# 12,000 lets every type show its first item with room for
# longer public URLs, payees and headlines; tests pin it on that world.
# With eleven types busy (sign changes, #638, and bank connections, #688,
# decision 179) the first round is about 12,200 characters even with the
# bank items carrying no message (measured on the busiest test world), so
# the budget was 13,000. With twelve (Other uncategorized transactions,
# #796: one item with its link and two actions, about 870 characters as a
# group) the first round measures about 13,200, so the budget is 14,000.
# Since #1186 (decisions 226 and 227) there are thirteen types: the type
# for pending rows an API token wrote is gone, and a split entries item
# carries its combinations' evidence (one two-entry combination is about
# 880 characters, at most three are listed). With every type but split
# entries busy the first round measures about 12,980; with all thirteen
# about 14,160, and the budget stays 14,000: the last type (Confirmed
# automatically, nothing to decide) then gives up its first item and
# ``truncated`` says so (tests pin both worlds).
# Since #1188 (decisions 231 and 232) there are fourteen: Unmatched entries
# (about 770 characters as a group with its first item) and a late bill's
# four ready calls in place of two (about 330 more). With all fourteen busy
# the first round measures about 15,020 and with every type but split
# entries about 13,840, so the budget is 15,000 and the same holds: only
# the last type gives up its first item when every type is busy.
# Since #1457 (decision 399) there are fifteen: Stale prices (about 640
# characters as a group with its first item: one account, its stale line
# and one Record price call); an occurrence a schedule entered (#1453,
# decision 398) is an Unmatched entries item, no new group. With all
# fifteen busy the first round measures about 15,720 and with every type
# but split entries about 14,540, so the budget is 15,700 and the same
# holds.
# Schedule changes (#1847) add a group and three decision calls. Keep room
# for every recommendation's first card in the all-types test. Late transfers
# (#1884) add one group with the account, amount, due day and reminder actions.
BUDGET_CHARS = 18700
DEFAULT_LIMIT = 3

_ITEM = "groups[].items[]"


class AttentionMore(TypedDict):
    """The existing tool call that pages the rest of a type."""

    tool: str
    arguments: dict[str, Any]


class AttentionCombinationEntry(TypedDict):
    """A waiting split entry of a supported combination (decision 227)."""

    transaction_id: str
    line: int
    date: str
    payee: NotRequired[str]
    memo: NotRequired[str]
    amount: NotRequired[str | None]
    # The split's date less the bank row's, in days (negative: before it).
    days_from_row: int


class AttentionBankRow(TypedDict):
    """The unconfirmed bank transaction of a supported combination."""

    transaction_id: str
    date: str
    amount: NotRequired[str | None]
    status: str
    description: NotRequired[str]


class AttentionCombination(TypedDict):
    """One bank transaction and the two or more waiting entries of its account that
    sum exactly to it, each dated inside the row window (decision 227):
    the evidence for one match. total is the entries' sum, difference the
    row's amount less it (0), same_payee whether every entry's split names
    the same payee."""

    row: AttentionBankRow
    entries: list[AttentionCombinationEntry]
    total: NotRequired[str | None]
    difference: NotRequired[str | None]
    same_payee: bool


class AttentionStaleHolding(TypedDict):
    """A line valued at a stale price (#1457): its symbol, the date of the
    price it is valued at, and its value at that price."""

    symbol: str
    price_as_of: str
    value: str | None


class AttentionItem(TypedDict):
    id: str
    url: str
    actions: list[Action]
    # A suggestion: its kind and its one-line headline (accounts by name).
    kind: NotRequired[str]
    headline: NotRequired[str]
    # A late bill, a late transfer or a transaction that needs review.
    payee: NotRequired[str | None]
    description: NotRequired[str]
    account: NotRequired[str | None]
    amount: NotRequired[str | None]
    date: NotRequired[str]
    aging_days: NotRequired[int]
    transaction_id: NotRequired[str]
    account_id: NotRequired[str]
    account_name: NotRequired[str]
    other_account_name: NotRequired[str | None]
    context_prefix: NotRequired[Literal["From", "To"] | None]
    due_on: NotRequired[str]
    currency: NotRequired[str]
    direction: NotRequired[Literal["in", "out"]]
    line: NotRequired[int | None]
    find_transaction: NotRequired[Literal["split_entry", "expected", "transfer_side"] | None]
    estimated: NotRequired[bool]
    date_estimated: NotRequired[bool]
    paused: NotRequired[bool]
    reason: NotRequired[str]
    category: NotRequired[str | None]
    # The transaction's tags, by name; line_tags only a split's lines have.
    tags: NotRequired[list[str]]
    line_tags: NotRequired[list[str]]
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
    # Split entries to merge (#1042, decision 227): one account's supported
    # combinations (the first three; ``combination_count`` when there are
    # more); ``undone`` counts the merges the bank's change of a pending row
    # took back this week.
    combinations: NotRequired[list[AttentionCombination]]
    combination_count: NotRequired[int]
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
    # Stale prices (#1457): the account's lines valued at a stale price, the
    # first five, largest first; holding_count when there are more.
    holdings: NotRequired[list[AttentionStaleHolding]]
    holding_count: NotRequired[int]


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
    short_help: NotRequired[str]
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
    # The review types: accounts with their register links.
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


# The types whose items are transactions: their ``id`` is the transaction's.
_TRANSACTION_GROUPS = frozenset(
    {"late_bills", "unmatched_entries", "uncategorized", "reconciliation_adjustments"}
)


def _tagged(session: Session, groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The groups with each listed transaction's tags on its item."""
    from purser import tags

    def transaction(group: dict[str, Any], item: dict[str, Any]) -> uuid.UUID | None:
        if group["key"] in _TRANSACTION_GROUPS:
            return uuid.UUID(str(item["id"]))
        found = item.get("transaction_id")
        return uuid.UUID(str(found)) if found else None

    ids = {t for g in groups for item in g["items"] if (t := transaction(g, item)) is not None}
    tagged: dict[Any, dict[str, list[str]]] = {**tags.names(session, ids), None: {}}
    return [
        {**g, "items": [{**item, **tagged[transaction(g, item)]} for item in g["items"]]}
        for g in groups
    ]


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
        description=(
            f"{_ITEM}.description",
            f"{_ITEM}.label",
            f"{_ITEM}.combinations[].row.description",
            f"{_ITEM}.combinations[].entries[].memo",
        ),
        amount=(
            f"{_ITEM}.amount",
            f"{_ITEM}.posted_amount",
            f"{_ITEM}.variance",
            f"{_ITEM}.combinations[].row.amount",
            f"{_ITEM}.combinations[].entries[].amount",
            f"{_ITEM}.combinations[].total",
            f"{_ITEM}.combinations[].difference",
        ),
        # Fixed words and ready-made calls: never value-scrubbed, so a payee
        # named like a label or an argument ("Skip", "match") cannot rewrite
        # them, and the calls stay executable under any withhold.
        skip=(
            "levels",
            "groups[].key",
            "groups[].title",
            "groups[].help",
            "groups[].short_help",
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
    """Everything that waits for the person, in one read: the web app's Needs
    attention page as data. Use it to show someone what to decide (in a
    messaging app, one message per item, its actions as buttons).

    groups has one entry per type with something in it; total counts the problem
    and decide types. Every item has url (opens Purser on it) and actions:
    [{label, tool, arguments, needs?}]. Each action is a complete call: call the
    named tool with arguments as given, adding a value for every name in needs
    (posted_id: from payment_candidates, once the person compared payee, date
    and amount). An item without actions is the person's to fix: tell them.
    Never change a setting yourself, ask for a bank password or guess a price.

    kind keeps one type: late_bills, unmatched_entries, late_transfers,
    reconciliation_adjustments, sign_changes, bank_connections,
    rules_to_closed_accounts, payment_variations, possible_transfers,
    split_entries, uncategorized, recommended_schedules, schedule_changes,
    category_rules, uncategorized_other, stale_prices or
    confirmed_automatically. account (id or path) keeps one account. limit is
    items per type (1 to 10); a group's more is the call that lists the rest.

    Details:

    groups come in this order, each with level, title and help. Problems (level
    problem): late_bills (planned payments, deposits and transfers past their
    date with nothing recorded yet: a schedule's occurrence, a one-off planned
    ahead, an uncleared imported row), unmatched_entries (a manual transaction
    recorded after the fact, or a schedule's occurrence entered on its date,
    that no bank transaction has matched, only the entry match window plus 2
    days past it (7 by default). Late transfers (late_transfers) wait past the
    affected account's reminder setting. For a recorded entry or transfer the
    bank transaction is what is missing; for a scheduled one ask whether it was
    paid, paid from another account or came in at another amount),
    reconciliation_adjustments, sign_changes (sign_change: the bank re-sent rows
    with the opposite sign, so it may have changed how it signs amounts; the
    item carries pairs, advice and the account's settings_url; Acknowledge once
    they have seen it), bank_connections (a bank login that needs the person:
    its institution, provider, code and action: simplefin_bridge, sign in again
    at SimpleFIN Bridge; another action, as a provider reports it; code
    con.access, with no institution: SimpleFIN Bridge refused Purser's own
    access, renew it there; no actions: tell the person),
    rules_to_closed_accounts (an active rule whose target account is closed, so
    it files nothing: rule, account and message; no actions: the person reopens
    the account or changes the rule). To decide (decide): payment_variations
    (suggestion kind match), possible_transfers (transfer_pair, then
    split_backing: a bank transaction that may be the other side of a split's
    account line), split_entries (below), uncategorized (bank transactions with
    no category), then any suggestion kind added later (its own type, no
    actions). Recommendations (recommended, optional): recommended_schedules
    (schedule), schedule_changes (schedule_update; proposed edits to an existing
    schedule), category_rules (split, then trade_rule; when the person wants
    none of a type's cards, dismiss_recommendation rejects them all for good,
    given its count), uncategorized_other (rows with no category that need no
    review, such as imported history: count 1, one item with rows, oldest_date,
    newest_date and q, the search_transactions q that lists them; categorize
    them with update_transaction or a rule; its actions, Snooze 30d and Don't
    show this again, are dismiss_recommendation calls, for when the person says
    so), stale_prices (one item per brokerage account whose holdings are valued
    at a price older than the price_stale_days setting: account, holdings (the
    first 5 lines, each symbol, price_as_of and value at that price;
    holding_count when more); url opens the account's holdings; Record price is
    record_price, needing the date and close, and the symbol when the item names
    several). Done for you (done): confirmed_automatically (what schedules'
    rules confirmed and the rows the import matched to a split entry in the last
    7 days; nothing to decide — unmerge undoes a split_backing item's match).
    split_entries (decide): one item per account whose bank transactions support
    a match of several split entries. combinations (the first 3;
    combination_count when more): each is one unconfirmed bank transaction (row)
    and two or more waiting entries dated within the row's window whose amounts
    sum exactly to it (entries, each with days_from_row), with total, difference
    (0) and same_payee. Show the person that evidence; Match
    (merge_split_entries, dry_run=true first) needs entries ([{transaction_id,
    line}]) and row_ids (the row's transaction_id) of the combination they
    choose. Purser never matches one itself. undone counts matches the bank's
    change of a pending transaction took back this week.

    total is what the web app shows on its Needs attention link. Uncategorized
    adds only its rows dated within its window (days, the
    attention_uncategorized_days setting): its count is every row, counted the
    recent ones. Every group has count and counted (what it adds to total; 0 for
    recommended and done); levels sums them per level, each with its title and
    help line. A group's short_help is the phrase beside its heading in the app.
    The review types carry accounts (with their register links).

    Each group lists its first items (at most limit, default 3, fitted to the
    response budget; truncated when the budget left one out): a type of several
    suggestion kinds lists its kinds in order (kinds: each kind's count), each
    oldest first, and every suggestion item names its kind. more is the existing
    call that lists the rest: list_suggestions with sort=oldest and offset for
    the first kind with items left (page on with offset; then call it for each
    later kind in kinds with offset 0), list_unmatched (keep rows by attention:
    late_bill or unmatched_entry), review_batch with the type's reason and
    offset (page on with offset, 25 a call).

    Labels are fixed words (the Purser UI's buttons) and never carry a payee,
    description or amount, so use them as button text. url holds ids only. needs
    names a category path for update_transaction, or the bank transaction's id
    as posted_id for match. A late bill's first action follows its account: with
    a bank feed "Find payment" ("Find deposit", "Find transfer"; match, needs
    posted_id: payment_candidates lists the bank transactions to choose from,
    best first, and the person compares payee, date and amount before you
    match), with none "Mark paid" ("Mark received", "Record transfer";
    settle_expected, needs the amount and date actually paid). Then "Change
    expected date" (reschedule_expected, needs date: this payment only), "Skip
    this payment" (an occurrence of a series) or "Cancel planned payment" (a
    one-time one), and "Remind me tomorrow" (remind_tomorrow: off this list
    until the next day, nothing else changes). An unmatched entry has "Find
    transaction" (or the Mark paid call where no bank feeds its account). A row
    no longer open is refused, saying what happened to it. A decision missing
    from actions (editing a draft first, activating a draft rule, undo) is made
    through url.

    kind also takes an old group key: match, for one, is read as the type it
    became, and review, which became two, is refused. total and levels always
    cover every type (of the account, when given), whatever kind keeps; with
    kind the headline leads with that type and its counts, then says the whole
    picture as "Everything together: ..."."""

    def op(session: Session) -> CallToolResult:
        picture = attention.picture(session, account_ref=account, kind=kind, limit=limit)
        base = {"total": picture["total"], "levels": picture["levels"]}
        payload = fit_groups(_tagged(session, picture["groups"]), base)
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
    # A split entries item: its combinations with their evidence.
    combinations: NotRequired[list[AttentionCombination]]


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
        description=(
            "items[].description",
            "items[].label",
            "items[].combinations[].row.description",
            "items[].combinations[].entries[].memo",
        ),
        amount=(
            "items[].amount",
            "items[].posted_amount",
            "items[].variance",
            "items[].combinations[].row.amount",
            "items[].combinations[].entries[].amount",
            "items[].combinations[].total",
            "items[].combinations[].difference",
        ),
    ),
)
async def attention_details(
    ids: list[str], account: str | None = None
) -> Annotated[CallToolResult, AttentionDetailsResult]:
    """For the needs_attention widget: the payees, descriptions, amounts and
    headlines of the items ids names (at most 50; a split entries item's
    combinations with their evidence), so the widget can draw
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
    decision: str,
    kind: str = attention.UNCATEGORIZED_OTHER,
    confirm_count: int | None = None,
    account: str | None = None,
) -> dict[str, Any]:
    """Dismiss a recommendation (write scope). Offer it only when the person
    says so.

    kind uncategorized_other (Other uncategorized transactions, not a
    suggestion): decision snooze hides it for 30 days, never until restored,
    restore shows it again. Only the recommendation goes: the count stays in
    describe's review.uncategorized_other. Its needs_attention item carries
    both as actions.

    kind recommended_schedules or category_rules (a Recommendations type of
    suggestion cards): decision reject rejects every open card of the type
    (snoozed ones are left alone) exactly and for good, as decide_suggestion
    rejects one: nothing suggests them again and there is no undo. Pass
    confirm_count, the type's count you read in needs_attention (with the
    same account): when it differs, nothing is rejected and the error gives
    the current count, so a card filed since is never dismissed unseen. Tell
    the person the count and that it is for good, and call it only when they
    agree. account (id or path) keeps the cards on that account. Answers
    {kind, dismissed}.

    No other type is dismissed: Problems and To decide wait for a decision.
    One suggestion is snoozed or rejected with decide_suggestion."""

    def op(session: Session) -> dict[str, Any]:
        from purser.mcp._registry import _principal, _token_row

        return attention.dismiss(
            session,
            type_key=kind,
            decision=decision,
            token=_token_row(session, _principal()),
            confirm_count=confirm_count,
            account_ref=account,
        )

    out = await _run(op)
    from purser import appsettings

    appsettings.invalidate()
    return out
