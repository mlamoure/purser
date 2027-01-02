"""What needs the person's attention: types, levels, counts and the picture
(issues #719 and #750, DESIGN §10, decisions 148 and 154).

Everything Purser asks a person to look at is sorted into **types** (the
heading a person reads) and **levels** (order, colour and whether the type
counts). ``TYPES`` is the one table of them: key, title, help line, level and
what each type holds (suggestion kinds, or one of the other sources), in
order; ``LEVELS`` gives each level its title and help line (#770). Nothing
else restates them: the REST summary (``summary``), the MCP
``needs_attention`` read (``picture``), the web app and the widget all read
them from here.

- ``problem`` and ``decide`` types are **counted**: ``counted`` is the number
  the web app shows in its navigation and the Dashboard card's header, and
  ``needs_attention``'s ``total``. ``recommended`` and ``done`` types report
  their own counts and never add to it.
- Uncategorized transactions have two numbers: every flagged row (the
  type's ``count``, as ``review.flagged_rows`` finds them) and the rows whose
  transaction date is within the last ``attention_uncategorized_days`` days of
  the ledger day (what the type adds to ``counted``). The web page shows
  recent rows and links to older ones in Transactions.
- A suggestion kind ``TYPES`` does not name (a kind added later) becomes its
  own type at level ``decide``, titled from the kind and counted, so it shows
  until someone classifies it; its items keep their headline and url and
  carry no actions until ``SUGGESTION_ACTIONS`` names them.

The counts come from count queries (``summary`` backs a number on every page
of the web app); the picture adds the items, in the card's order: a type that
holds several suggestion kinds lists its kinds in ``TYPES`` order, each
oldest first.

Every item carries a ``url`` (an absolute link into the Purser UI that opens
that item, carrying ids only) and ``actions``: the decisions it accepts, each
a ready-made call of an existing MCP tool, ``{label, tool, arguments}`` plus
``needs`` when the person still has to supply a value. ``actions_for`` is the
one place that decides them, so other surfaces can reuse it. Labels are
fixed phrases, the words the Purser UI's buttons use; they never carry a
payee, a description or an amount.
"""

import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, NotRequired, TypedDict
from urllib.parse import urlencode

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from purser.config import get_settings
from purser.ledger import LedgerError

# The sources a type can hold besides suggestion kinds. ``late_bills``,
# ``unmatched_entries``, ``review`` and ``auto_confirmed`` are also what
# ``actions_for`` takes for those items (with a suggestion kind for a
# suggestion).
LATE_BILLS = "late_bills"
# Late entries recorded after the fact (#1188, decision 232), and
# occurrences a schedule entered on their date (#1453, decision 398):
# waiting for a bank row that has not come, never a bill.
UNMATCHED_ENTRIES = "unmatched_entries"
LATE_TRANSFERS = "late_transfers"
AUTO_CONFIRMED = "auto_confirmed"
REVIEW = "review"
# Bank logins that need the person (#688): SimpleFIN and Plaid alike.
BANK_CONNECTIONS = "bank_connections"
RULES_TO_CLOSED = "rules_to_closed_accounts"
# Split entries a bank row could settle together (#1042, decision 185, as
# amended by 227): one item per account, its supported combinations (one
# bank row, two or more waiting entries, the same total exactly) with their
# evidence. Never merged by Purser.
SPLIT_ENTRIES = "split_entries"
REVIEW_UNCATEGORIZED = "review:uncategorized"
REVIEW_ADJUSTMENT = "review:reconciliation_adjustment"
# Rows with no category that need no review (#796): one recommendation.
UNCATEGORIZED_OTHER = "uncategorized_other"
# Holdings valued at a stale price (#1457, decision 399): one recommendation
# per brokerage account, naming the lines.
STALE_PRICES = "stale_prices"
# How long Snooze 30d hides it (by ledger day), as a suggestion's snooze.
SNOOZE_DAYS = 30
# What dismiss_recommendation takes for Other uncategorized transactions, and
# the value "never" stores.
DISMISS_DECISIONS = ("snooze", "never", "restore")
# What it takes for a Recommendations type of suggestion cards (#1192): every
# open card of the type, rejected for good.
DISMISS_ALL = "reject"
HIDDEN_ALWAYS = "always"


@dataclass(frozen=True)
class Level:
    key: str
    title: str
    # Whether its types add to ``counted``.
    counted: bool
    # One short line: what the level means for the person (#770).
    help: str


LEVELS: tuple[Level, ...] = (
    Level("problem", "Problems", True, "Something may be wrong. Check these first."),
    Level("decide", "To decide", True, "Waiting for your decision. These count toward the total."),
    # The key stays ``recommended``; the title reads as a heading (#770).
    Level(
        "recommended",
        "Recommendations",
        False,
        "Optional. Things Purser could do for you from now on.",
    ),
    Level(
        "done",
        "Done for you",
        False,
        "Matched for you. Nothing to decide; send one to review if it looks wrong.",
    ),
)
LEVEL_KEYS = tuple(level.key for level in LEVELS)
# The level of a suggestion kind ``TYPES`` does not name: counted, so a kind
# added later shows until someone classifies it.
UNKNOWN_KIND_LEVEL = "decide"


@dataclass(frozen=True)
class AttentionType:
    key: str
    title: str
    level: str
    # One short line: what the type holds, in the person's words.
    help: str
    # The suggestion kinds it holds, in the order its items are listed...
    kinds: tuple[str, ...] = ()
    # ...or the one other source it holds.
    source: str | None = None
    short_help: str | None = None


# THE table (#750): every type, in order (levels in LEVELS order).
TYPES: tuple[AttentionType, ...] = (
    AttentionType(
        "late_bills",
        "Late bills",
        "problem",
        "Planned payments and deposits past their date with nothing recorded yet. "
        "Find the payment or say what happened.",
        source=LATE_BILLS,
        short_help="Past their date, nothing recorded",
    ),
    AttentionType(
        "unmatched_entries",
        "Unmatched entries",
        "problem",
        "Entries you or a schedule recorded that no bank transaction has matched. "
        "Find the transaction or correct the entry.",
        source=UNMATCHED_ENTRIES,
        short_help="Entered, but no bank transaction yet",
    ),
    AttentionType(
        LATE_TRANSFERS,
        "Late transfers",
        "problem",
        "Transfers still waiting to clear past their account's reminder setting.",
        source=LATE_TRANSFERS,
        short_help="Waiting past the account's reminder",
    ),
    AttentionType(
        "reconciliation_adjustments",
        "Reconciliation adjustments",
        "problem",
        "A reconcile posted a difference nobody has explained or accepted.",
        source=REVIEW_ADJUSTMENT,
        short_help="A difference nobody has explained",
    ),
    AttentionType(
        "sign_changes",
        "Bank sign changes",
        "problem",
        "A bank re-sent transactions with the opposite sign: new ones on that account may be "
        "landing backwards.",
        kinds=("sign_change",),
        short_help="Sent again with the opposite sign",
    ),
    AttentionType(
        "bank_connections",
        "Bank connections",
        "problem",
        "A bank login needs you: sign in again at SimpleFIN Bridge.",
        source=BANK_CONNECTIONS,
        short_help="A bank login needs you",
    ),
    AttentionType(
        "rules_to_closed_accounts",
        "Rules to closed accounts",
        "problem",
        "An active rule sends rows to an account that is closed, so it files nothing. "
        "Reopen the account or change the rule.",
        source=RULES_TO_CLOSED,
        short_help="A rule files to a closed account",
    ),
    AttentionType(
        "payment_variations",
        "Confirm matches",
        "decide",
        "Compare bank transactions with their planned payments before confirming.",
        kinds=("match",),
        short_help="Is this the planned payment?",
    ),
    AttentionType(
        "possible_transfers",
        "Possible transfers",
        "decide",
        "Bank transactions that may be one movement between your accounts, or the bank transaction "
        "of a split's account line.",
        kinds=("transfer_pair", "split_backing"),
        short_help="One movement between your accounts?",
    ),
    AttentionType(
        "split_entries",
        "Split entries to match",
        "decide",
        "A bank transaction that equals several split lines counted before it came. Review and "
        "match it with the lines it covers.",
        source=SPLIT_ENTRIES,
        short_help="One bank transaction for several split lines?",
    ),
    AttentionType(
        "uncategorized",
        "Uncategorized transactions",
        "decide",
        "Bank transactions with no category. Find older ones in Transactions.",
        source=REVIEW_UNCATEGORIZED,
        short_help="No category yet",
    ),
    AttentionType(
        "recommended_schedules",
        "Recommended scheduled transactions",
        "recommended",
        "Repeating payments to schedule for your forecast. "
        "Creating a scheduled transaction sends no payment.",
        kinds=("schedule",),
        short_help="Repeating payments to add to your forecast",
    ),
    AttentionType(
        "schedule_changes",
        "Proposed schedule changes",
        "recommended",
        "Changes your agent suggests for existing scheduled transactions.",
        kinds=("schedule_update",),
        short_help="Changes your agent suggests",
    ),
    AttentionType(
        "category_rules",
        "Category rules",
        "recommended",
        "Ways to file incoming transactions like ones you filed before. "
        "A new rule stays a draft until you activate it.",
        kinds=("split", "trade_rule"),
        short_help="File transactions like these the same way",
    ),
    AttentionType(
        "uncategorized_other",
        "Other uncategorized transactions",
        "recommended",
        "Transactions with no category that need no review, such as imported history. "
        "Categorize them for complete reports.",
        source=UNCATEGORIZED_OTHER,
        short_help="Older transactions with no category",
    ),
    AttentionType(
        "stale_prices",
        "Stale prices",
        "recommended",
        "Holdings still valued at an old price, so the account's value and net worth may be "
        "off. Record a newer price.",
        source=STALE_PRICES,
        short_help="Still valued at an old price",
    ),
    AttentionType(
        "confirmed_automatically",
        "Confirmed automatically",
        "done",
        "Matched by a schedule's rule, or to a split entry, in the last 7 days. Nothing to decide.",
        source=AUTO_CONFIRMED,
        short_help="Matched for you in the last 7 days",
    ),
)

# The keys links issued before #750 carry (``/?attention=<key>``): the
# Dashboard groups, which are now types. A kind with no entry is its own
# type under its own key. ``needs_attention``'s ``kind`` takes them too.
LEGACY_KEYS: dict[str, str] = {
    "late_bills": "late_bills",
    "match": "payment_variations",
    "transfer_pair": "possible_transfers",
    # Not an old link key: a kind added since (#627) resolves to its type, as
    # every kind does for needs_attention's ``kind``.
    "split_backing": "possible_transfers",
    "split": "category_rules",
    "schedule": "recommended_schedules",
    "schedule_update": "schedule_changes",
    "transfer_link": "category_rules",
    "trade_rule": "category_rules",
    "auto_confirmed": "confirmed_automatically",
    # Added after #750 (#638): the kind's name reaches its type too.
    "sign_change": "sign_changes",
}
# Old keys that became several types, so they name none: an old
# ``/?attention=review`` link (no account) showed both review reasons
# together, so it opens the page unfiltered (with ``account`` it still
# forwards to the register), and ``kind="review"`` is refused with the types
# it became.
SPLIT_LEGACY_KEYS: dict[str, tuple[str, ...]] = {
    "review": ("uncategorized", "reconciliation_adjustments"),
}

# Per type, at most this many items are read; the MCP tool's ``limit``.
MAX_ITEMS = 10
# A review type names at most this many accounts (the Dashboard lists each
# account with rows to review, by name).
REVIEW_ACCOUNTS_SHOWN = 3
# A split entries item lists at most this many of its account's supported
# combinations (``combination_count`` says how many there are when more;
# the item's url opens them all): one item stays inside the response budget.
COMBINATIONS_SHOWN = 3
# A stale prices item names at most this many of its account's lines
# (``holding_count`` says how many there are when more), for the same reason.
STALE_HOLDINGS_SHOWN = 5


class Action(TypedDict):
    """One decision an item accepts, as a ready-made MCP tool call."""

    label: str
    tool: str
    arguments: dict[str, Any]
    # Argument names the person still has to supply (a category, a bank row).
    needs: NotRequired[list[str]]


# decide_suggestion's arguments beside suggestion_id, by button. reject_scope
# is left at its default ("exact") unless the button means "never again".
_ACCEPT: dict[str, Any] = {"decision": "accept"}
_SNOOZE: dict[str, Any] = {"decision": "snooze"}  # the default snooze is 30 days
_REJECT: dict[str, Any] = {"decision": "reject"}
_NEVER: dict[str, Any] = {"decision": "reject", "reject_scope": "counterparty"}

# What each suggestion card's buttons do (SuggestionCard.tsx), as labels and
# decide_suggestion arguments. Buttons no MCP tool can carry out today, and
# those that need a structured value a person cannot tap (Edit first, Edit &
# accept, Edit…), are left out: the item's url opens the card for them.
SUGGESTION_ACTIONS: dict[str, tuple[tuple[str, dict[str, Any]], ...]] = {
    "match": (("Confirm match", _ACCEPT), ("Not this one", _REJECT)),
    "transfer_pair": (
        ("Link as transfer", _ACCEPT),
        ("Snooze 30d", _SNOOZE),
        ("Not a transfer", _REJECT),
    ),
    "split_backing": (
        ("Match to the split entry", _ACCEPT),
        ("Snooze 30d", _SNOOZE),
        ("Not this one", _REJECT),
    ),
    "split": (
        ("Split like this", _ACCEPT),
        ("Snooze 30d", _SNOOZE),
        ("Reject this one", _REJECT),
        ("Never for this payee", _NEVER),
    ),
    "schedule_update": (
        ("Apply changes", _ACCEPT),
        ("Snooze 30d", _SNOOZE),
        ("Reject", _REJECT),
    ),
    "schedule": (
        ("Create scheduled transaction", _ACCEPT),
        ("Snooze 30d", _SNOOZE),
        ("Reject this one", _REJECT),
        ("Never for this payee", _NEVER),
    ),
    "trade_rule": (
        ("Create draft rule", _ACCEPT),
        ("Snooze 30d", _SNOOZE),
        ("Reject this one", _REJECT),
        ("Never for this account", _NEVER),
    ),
    # A sign change is a problem to acknowledge, not an offer (#638).
    "sign_change": (("Acknowledge", _ACCEPT),),
}
# A late bill (#1188, decision 231). Its first action follows the account
# and what the money does: with a bank feed the person finds the bank row
# that settled it; with none they say what was paid. Then its date, and the
# More menu's: skip an occurrence of a series or cancel a one-time payment,
# and leave it out until tomorrow.
FIND_ROW = {"payment": "Find payment", "income": "Find deposit", "transfer": "Find transfer"}
SETTLE = {"payment": "Mark paid", "income": "Mark received", "transfer": "Record transfer"}
CHANGE_DATE = "Change expected date"
SKIP_PAYMENT = "Skip this payment"
CANCEL_PAYMENT = "Cancel planned payment"
REMIND_TOMORROW = "Remind me tomorrow"
# An unmatched entry: the same search, in the entry's words.
FIND_TRANSACTION = "Find transaction"
# A transaction that needs review: give it a category (both reasons), or
# accept a reconciliation adjustment as it is (the register's Accept…).
SET_CATEGORY = "Set category"
ACCEPT_ADJUSTMENT = "Accept"
# Split entries (#1042): merge a supported combination's entries with its
# bank row. Keep is the account reconciliation's (decision 228), in the
# register, for an entry no row will settle: never an action here.
MERGE = "Match"
# Other uncategorized transactions: hide it for 30 days, or for good.
SNOOZE = "Snooze 30d"
DONT_SHOW_AGAIN = "Don't show this again"
# Stale prices: record a newer close of a symbol by hand.
RECORD_PRICE = "Record price"

# Every label an action can carry: the fixed set (tests pin it).
LABELS: frozenset[str] = frozenset(
    {label for buttons in SUGGESTION_ACTIONS.values() for label, _ in buttons}
    | {*FIND_ROW.values(), *SETTLE.values(), FIND_TRANSACTION}
    | {CHANGE_DATE, SKIP_PAYMENT, CANCEL_PAYMENT, REMIND_TOMORROW}
    | {SET_CATEGORY, ACCEPT_ADJUSTMENT, MERGE, SNOOZE, DONT_SHOW_AGAIN, RECORD_PRICE}
)


def actions_for(group: str, item: Mapping[str, Any]) -> list[Action]:
    """The decisions an item accepts — the one function that decides them.

    ``group`` is where the item comes from: a suggestion kind (the item's
    ``kind``), or ``late_bills`` / ``unmatched_entries`` / ``review`` (a row
    of either review type) / ``auto_confirmed``; ``item`` carries the ids
    the calls need: ``id`` always; ``schedule_id``, ``flow``, ``connected``
    and ``one_time`` for a late bill or an unmatched entry (the unmatched
    report's fields); ``reason`` and ``category`` for a review row;
    ``symbols`` for a stale prices item. A kind or source with no mapping
    gets no actions."""
    item_id = str(item["id"])
    if group in SUGGESTION_ACTIONS:
        return [
            Action(
                label=label,
                tool="decide_suggestion",
                arguments={"suggestion_id": item_id, **arguments},
            )
            for label, arguments in SUGGESTION_ACTIONS[group]
        ]
    if group in (LATE_BILLS, UNMATCHED_ENTRIES):
        flow = str(item.get("flow") or "payment")
        entry = group == UNMATCHED_ENTRIES
        # An unmatched entry waits for a bank row, so it is always on an
        # account a feed sends one for (decision 461).
        if entry or item.get("connected", True):
            # The bank row that settled it: payment_candidates lists the
            # ones to choose from, best first.
            first = Action(
                label=FIND_TRANSACTION if entry else FIND_ROW[flow],
                tool="match",
                arguments={"expected_id": item_id},
                needs=["posted_id"],
            )
        else:
            # No bank feed: nothing will arrive, so the person says what was
            # paid and when.
            first = Action(
                label=SETTLE[flow],
                tool="settle_expected",
                arguments={"transaction_id": item_id},
                needs=["amount", "date"],
            )
        if entry:
            # Edit entry is the register's form (the item's url).
            return [first]
        return [
            first,
            Action(
                label=CHANGE_DATE,
                tool="reschedule_expected",
                arguments={"transaction_id": item_id},
                needs=["date"],
            ),
            # An occurrence of a series is skipped; a one-time payment (no
            # schedule, or a one-time one) is cancelled. Both void the row.
            Action(
                label=CANCEL_PAYMENT if item.get("one_time") else SKIP_PAYMENT,
                tool="skip_instance" if item.get("schedule_id") else "void_transaction",
                arguments={"transaction_id": item_id},
            ),
            Action(
                label=REMIND_TOMORROW,
                tool="remind_tomorrow",
                arguments={"transaction_id": item_id},
            ),
        ]
    if group == SPLIT_ENTRIES:
        # An item holding only merges the bank's change took back has no
        # combination to merge. The person picks one of the item's
        # combinations: its entries ({transaction_id, line}) and its row's
        # id are the two values the call needs.
        if not item.get("has_combinations", True):
            return []
        return [
            Action(
                label=MERGE,
                tool="merge_split_entries",
                arguments={"account": item_id},
                needs=["entries", "row_ids"],
            )
        ]
    if group == REVIEW:
        actions = []
        if item.get("reason") == "reconciliation_adjustment":
            actions.append(
                Action(
                    label=ACCEPT_ADJUSTMENT,
                    tool="accept_reconciliation_adjustment",
                    arguments={"transaction_id": item_id},
                )
            )
        # A split names no single category: its lines are changed in the
        # split editor (the url), not with one category.
        if item.get("category") is not None:
            actions.append(
                Action(
                    label=SET_CATEGORY,
                    tool="update_transaction",
                    arguments={"transaction_id": item_id},
                    needs=["category"],
                )
            )
        return actions
    if group == UNCATEGORIZED_OTHER:
        # Not a suggestion row: dismiss_recommendation hides the type.
        return [
            Action(
                label=label,
                tool="dismiss_recommendation",
                arguments={"kind": UNCATEGORIZED_OTHER, "decision": decision},
            )
            for label, decision in ((SNOOZE, "snooze"), (DONT_SHOW_AGAIN, "never"))
        ]
    if group == STALE_PRICES:
        # One call however many lines are stale: the symbol is given when
        # there is one, else the person picks one of the item's.
        symbols = list(item.get("symbols") or ())
        one = len(symbols) == 1
        return [
            Action(
                label=RECORD_PRICE,
                tool="record_price",
                arguments={"symbol": symbols[0]} if one else {},
                needs=["date", "close"] if one else ["symbol", "date", "close"],
            )
        ]
    return []


# ---------------------------------------------------------------------------
# Dismissing recommendations (#796; whole types of cards, #1192)
# ---------------------------------------------------------------------------


def uncategorized_other_hidden() -> bool:
    """Whether the person hid Other uncategorized transactions: for good,
    or snoozed until a ledger day not reached yet. An unreadable stored
    value reads as shown."""
    from datetime import date as date_type

    from purser import appsettings, clock

    raw = appsettings.overrides().get(appsettings.UNCATEGORIZED_OTHER_HIDDEN_KEY)
    if raw == HIDDEN_ALWAYS:
        return True
    if isinstance(raw, str):
        try:
            return clock.ledger_today() < date_type.fromisoformat(raw)
        except ValueError:
            return False
    return False


def dismisses_all(type_key: str) -> bool:
    """Whether ``type_key`` takes Dismiss all (#1192, decision 235)."""
    return type_key in {"recommended_schedules", "category_rules"}


def dismiss(
    session: Session,
    *,
    type_key: str,
    decision: str,
    token: Any,
    confirm_count: int | None = None,
    account_ref: str | None = None,
) -> dict[str, Any]:
    """Dismiss a recommendation (``dismiss_recommendation``,
    ``POST /attention/dismiss``).

    Other uncategorized transactions (#796), which is not a suggestion row:
    ``snooze`` hides it for ``SNOOZE_DAYS`` ledger days, ``never`` until it
    is restored, ``restore`` shows it again. Only the recommendation goes:
    its count stays on ``GET /transactions/review-summary`` and
    ``describe``. Audited as the settings change it is (``config.update`` /
    ``config.reset``). The caller commits, then calls
    ``appsettings.invalidate()``.

    A Recommendations type of suggestion cards (``dismisses_all``; #1192,
    decision 235): ``reject`` rejects every open card of the type (of
    ``account_ref``, either side, when given; snoozed ones are left alone),
    exactly and for good, as rejecting each card does: one audit row and
    one event each, and no undo. ``confirm_count`` must be the number of
    those cards now, the count the caller read, so a card filed since is
    never dismissed unseen; otherwise it is refused with the current count.
    Returns ``{kind, dismissed}``. The caller commits."""
    from purser import appsettings, clock
    from purser import suggestions as suggestions_service

    if dismisses_all(type_key):
        if decision != DISMISS_ALL:
            raise LedgerError(
                f"decision must be {DISMISS_ALL} for {type_key}: it rejects every open "
                "card of the type for good"
            )
        t = next(t for t in TYPES if t.key == type_key)
        rows = suggestions_service.open_rows(session, kinds=t.kinds, account_ref=account_ref)
        if confirm_count != len(rows):
            raise LedgerError(
                f"{t.title}: {len(rows)} open now; re-send with confirm_count={len(rows)} "
                "to reject them all for good"
            )
        suggestions_service.reject_all(session, rows, token=token)
        return {"kind": type_key, "dismissed": len(rows)}
    if type_key != UNCATEGORIZED_OTHER:
        offered = ", ".join([*(t.key for t in TYPES if dismisses_all(t.key)), UNCATEGORIZED_OTHER])
        raise LedgerError(
            f"kind must be one of {offered}: only Recommendations are dismissed; a suggestion "
            "is snoozed or rejected with decide_suggestion"
        )
    if decision not in DISMISS_DECISIONS:
        raise LedgerError(f"decision must be one of {', '.join(DISMISS_DECISIONS)}")
    key = appsettings.UNCATEGORIZED_OTHER_HIDDEN_KEY
    if decision == "restore":
        appsettings.reset_value(session, key, actor_token_id=token.id)
        return {"kind": type_key, "hidden": False, "until": None}
    until = (
        (clock.ledger_today() + timedelta(days=SNOOZE_DAYS)).isoformat()
        if decision == "snooze"
        else None
    )
    appsettings.set_values(session, {key: until or HIDDEN_ALWAYS}, actor_token_id=token.id)
    return {"kind": type_key, "hidden": True, "until": until}


# ---------------------------------------------------------------------------
# Links (carry ids only)
# ---------------------------------------------------------------------------


def _base() -> str:
    return get_settings().public_url.rstrip("/")


PAGE_PATH = "/needs-attention"
RULES_PAGE_PATH = "/settings/categories/rules"


def closed_target_message(rule: str, account: str) -> str:
    """The warning for a rule whose target account is closed (decision 201)."""
    return (
        f"Rule {rule} sends rows to {account}, which is closed: "
        "reopen the account or change the rule."
    )


def page_url(type_key: str, card: object | None = None) -> str:
    """The Needs attention page with ``type_key`` selected and, given
    ``card``, that card in view: ``/needs-attention?type=<key>[&card=<id>]``.
    A browser that loads the path directly gets the Purser UI: no REST route
    has it, so the server answers with the app, which moves the path into its
    hash route (frontend/src/lib/hashRoute.ts; tests/test_ui_serving.py)."""
    query = [("type", type_key)] + ([("card", str(card))] if card is not None else [])
    return f"{_base()}{PAGE_PATH}?{urlencode(query)}"


def feed_settings_url(account_id: object) -> str:
    """An account's feed settings in the Purser UI: ``/?attention=feed&account=<id>``,
    which the Purser UI forwards to the account's page with its feed settings
    in view (landing on ``/`` for the reason ``register_url`` gives)."""
    return f"{_base()}/?{urlencode([('attention', 'feed'), ('account', str(account_id))])}"


def holdings_url(account_id: object) -> str:
    """An account's holdings in the Purser UI: ``/?attention=holdings&account=<id>``,
    which the Purser UI forwards to the account's Holdings tab (landing on
    ``/`` for the reason ``register_url`` gives)."""
    return f"{_base()}/?{urlencode([('attention', 'holdings'), ('account', str(account_id))])}"


def transactions_url(q: str, *, account: object | None = None) -> str:
    """The Transactions page with the search ``q`` (and ``account``):
    ``/?attention=transactions&q=<q>[&account=<id>]``, which the Purser UI
    forwards to the page (landing on ``/`` because a browser that loads
    ``/transactions`` directly reaches the REST route of that path)."""
    query = [("attention", "transactions"), ("q", q)]
    if account is not None:
        query.append(("account", str(account)))
    return f"{_base()}/?{urlencode(query)}"


# What a sign-change item tells the person to do while Purser has no sign
# rules (#638 phase 1): a fixed phrase, never bank text.
SIGN_CHANGE_ADVICE = (
    "Check the account's new transactions. Copies of transactions Purser already had were "
    "skipped. If the bank now sends every kind of transaction with the opposite sign, choose "
    "Reverse amounts in Bank feed settings, then correct any new transaction that landed backwards."
)
# The mirrored pairs an item shows (the card shows more).
SIGN_CHANGE_PAIRS_SHOWN = 3


def _sign(amount: object) -> str:
    return "negative" if str(amount).startswith("-") else "positive"


def sign_change_item(draft: Mapping[str, Any]) -> dict[str, Any]:
    """What a sign-change item adds to its headline: the evidence (each
    mirrored pair's date and the sign the bank used before and now, no
    amounts), how many there are, the account's feed settings and what to
    do."""
    pairs = list(draft.get("pairs") or [])
    out: dict[str, Any] = {
        "pairs": [
            {"date": p.get("date"), "was": _sign(p.get("was")), "now": _sign(p.get("now"))}
            for p in pairs[:SIGN_CHANGE_PAIRS_SHOWN]
        ],
        "rows": int(draft.get("count") or len(pairs)),
        "skipped": int(draft.get("skipped") or 0),
        "advice": SIGN_CHANGE_ADVICE,
    }
    if draft.get("account_id"):
        out["settings_url"] = feed_settings_url(draft["account_id"])
    return out


def register_url(account_id: object, *, transaction: object | None = None) -> str:
    """An account register filtered to the rows that need review, with
    ``transaction`` scrolled into view:
    ``/?attention=review&account=<id>[&transaction=<id>]``,
    which the Purser UI forwards to the register. The link lands on ``/``
    because a browser that loads ``/accounts/<id>`` directly reaches the REST
    route of that path, not the Purser UI (only in-app navigation reaches the
    register's own path)."""
    query = [("attention", REVIEW), ("account", str(account_id))]
    if transaction is not None:
        query.append(("transaction", str(transaction)))
    return f"{_base()}/?{urlencode(query)}"


# ---------------------------------------------------------------------------
# Types and counts
# ---------------------------------------------------------------------------

UNKNOWN_KIND_HELP = "Suggestions of a kind this version of Purser has no heading for yet."


def _title(kind: str) -> str:
    """A kind ``TYPES`` does not name reads as its words
    ("sign_change" -> "Sign change")."""
    words = kind.replace("_", " ").strip()
    return words[:1].upper() + words[1:]


def all_types(kinds: Sequence[str] = ()) -> list[AttentionType]:
    """``TYPES``, plus a type for each suggestion kind of ``kinds`` that no
    type holds (a kind added later): titled from the kind, at
    ``UNKNOWN_KIND_LEVEL``, after that level's named types. In order."""
    named = {kind for t in TYPES for kind in t.kinds}
    unknown = [
        AttentionType(kind, _title(kind), UNKNOWN_KIND_LEVEL, UNKNOWN_KIND_HELP, kinds=(kind,))
        for kind in dict.fromkeys(kinds)
        if kind not in named
    ]
    return [t for level in LEVEL_KEYS for t in (*TYPES, *unknown) if t.level == level]


def type_keys() -> list[str]:
    """Every type ``kind`` may name, in order: the table's, then any
    suggestion kind it does not hold."""
    from purser import suggestions

    return [t.key for t in all_types(suggestions.KINDS)]


def legacy_keys_for(type_key: str) -> list[str]:
    """The pre-#750 link keys (``/?attention=<key>``) that land on
    ``type_key``, in ``LEGACY_KEYS`` order. An unknown kind's own type is
    reached by its kind, which is its key."""
    keys = [old for old, new in LEGACY_KEYS.items() if new == type_key]
    if not keys and type_key not in {t.key for t in TYPES}:
        keys = [type_key]
    return keys


def type_title(key: str) -> str:
    """A type's title: the table's, or an unknown kind's in words."""
    from purser import suggestions

    return next((t.title for t in all_types(suggestions.KINDS) if t.key == key), _title(key))


def type_for_legacy_key(key: str) -> str | None:
    """The type a pre-#750 link's ``attention=<key>`` means: ``LEGACY_KEYS``,
    none for a key that became several types (``SPLIT_LEGACY_KEYS``), else
    the key itself (a type key, or an unknown kind's own type)."""
    if key in SPLIT_LEGACY_KEYS:
        return None
    return LEGACY_KEYS.get(key, key)


def resolve_kind(kind: str, keys: Sequence[str]) -> str:
    """``needs_attention``'s ``kind``: a type key (``keys``), or an old group
    key that became exactly one type (an older copy of a skill may still
    pass one). A key that became several types, or names nothing, is
    refused."""
    if kind in keys:
        return kind
    if kind in SPLIT_LEGACY_KEYS:
        became = ", ".join(SPLIT_LEGACY_KEYS[kind])
        raise LedgerError(f"kind {kind} is no longer one type: it became {became}; pass one")
    mapped = LEGACY_KEYS.get(kind)
    if mapped is not None and mapped in keys:
        return mapped
    raise LedgerError(f"kind must be one of {', '.join(keys)}")


@dataclass(frozen=True)
class _Tally:
    """Every count the types are made from, for all accounts or one."""

    account_id: uuid.UUID | None
    suggestions: dict[str, int]
    late: int
    # Late entries recorded after the fact (decision 232).
    entries: int
    uncategorized: int
    uncategorized_recent: int
    adjustments: int
    # The rows with no category that need no review (#796), and their dates.
    uncategorized_other: dict[str, Any]
    # The person snoozed or hid that recommendation (its count stays).
    other_hidden: bool
    confirmed: int
    days: int
    bank_logins: tuple[dict[str, Any], ...] = ()
    split_entries: int = 0
    rules_to_closed: int = 0
    # Brokerage accounts with a line valued at a stale price (#1457).
    stale_prices: int = 0
    late_transfers: tuple[dict[str, Any], ...] = ()

    def count(self, t: AttentionType) -> int:
        if t.kinds:
            return sum(self.suggestions.get(kind, 0) for kind in t.kinds)
        return {
            LATE_BILLS: self.late,
            UNMATCHED_ENTRIES: self.entries,
            LATE_TRANSFERS: len(self.late_transfers),
            REVIEW_UNCATEGORIZED: self.uncategorized,
            REVIEW_ADJUSTMENT: self.adjustments,
            AUTO_CONFIRMED: self.confirmed,
            BANK_CONNECTIONS: len(self.bank_logins),
            RULES_TO_CLOSED: self.rules_to_closed,
            SPLIT_ENTRIES: self.split_entries,
            STALE_PRICES: self.stale_prices,
            # One recommendation, however many rows it is about, unless the
            # person snoozed or hid it.
            UNCATEGORIZED_OTHER: (
                1 if self.uncategorized_other["count"] and not self.other_hidden else 0
            ),
        }[t.source or ""]

    def counted(self, t: AttentionType) -> int:
        """What ``t`` adds to ``counted``: nothing at a level that does not
        count, the rows within the window for uncategorized, else all."""
        if not next(level for level in LEVELS if level.key == t.level).counted:
            return 0
        if t.source == REVIEW_UNCATEGORIZED:
            return self.uncategorized_recent
        return self.count(t)


def _tally(session: Session, account_ref: str | None) -> _Tally:
    """Count queries only: the suggestions by kind (one), late bills and
    unmatched entries (one each), the batched evidence for due transfers,
    the review reasons, the recent uncategorized rows and the rows with no
    category that need no review (one) and what rules confirmed this week
    (one), the accounts with a stale price (one), plus resolving
    ``account_ref``. A pending row an API token wrote
    is no type here (decision 226): it is a pending row like any other."""
    from purser import ledger as ledger_service
    from purser import matching, review, split_backing, transfer_alerts
    from purser import suggestions as suggestions_service
    from purser.models import Transaction

    account = ledger_service.resolve_account(session, account_ref) if account_ref else None
    account_id = account.id if account is not None else None
    since, days = review.attention_cutoff()

    uncategorized = recent = adjustments = 0
    other: dict[str, Any] = {"count": 0}
    # The review counts are per real account (review.summary's per-account
    # block): a category's own filter has none.
    if account is None or not account.is_virtual:
        # One statement over the predicate's rows: both reasons, the recent
        # uncategorized ones, and the rows with no category that need no
        # review (#796).
        rows = review.review_rows(account_id=account_id).subquery("review_rows")
        is_uncategorized = rows.c.reason == review.REASON_UNCATEGORIZED
        is_other = review.is_uncategorized_other(rows)
        reasons = (
            select(
                func.count().filter(is_uncategorized),
                func.count().filter(and_(is_uncategorized, Transaction.date >= since)),
                func.count().filter(rows.c.reason == review.REASON_ADJUSTMENT),
                func.count().filter(is_other),
                func.min(Transaction.date).filter(is_other),
                func.max(Transaction.date).filter(is_other),
            )
            .select_from(rows)
            .join(Transaction, Transaction.id == rows.c.id)
        )
        uncategorized, recent, adjustments, other_count, oldest, newest = session.execute(
            reasons
        ).one()
        other = review.other_block(other_count, oldest, newest)

    from purser.feed import health

    bank_logins = health.login_problems(session)
    if account is not None:
        # Narrowed to one account: the logins of the connection it is fed by.
        bank_logins = [
            login
            for login in bank_logins
            if login["connection_id"] == account.connection_id
            and login.get("account_id") in (None, account.id)
        ]
    from purser import merges
    from purser import rules as rules_service

    return _Tally(
        stale_prices=stale_count(session, account),
        split_entries=merges.attention_count(session, account_id=account_id),
        rules_to_closed=len(rules_service.closed_target_rules(session, account_id=account_id)),
        bank_logins=tuple(bank_logins),
        account_id=account_id,
        suggestions=suggestions_service.open_counts(session, account_ref=account_ref),
        late=matching.late_expected_count(session, account_id=account_id),
        entries=matching.late_expected_count(session, account_id=account_id, entries=True),
        late_transfers=tuple(
            item.model_dump(mode="json") for item in transfer_alerts.late_items(session, account_id)
        ),
        uncategorized=int(uncategorized),
        uncategorized_recent=int(recent),
        adjustments=int(adjustments),
        uncategorized_other=other,
        other_hidden=uncategorized_other_hidden(),
        # What schedules' rules confirmed and what the split attach step
        # attached (decision 180): one Done for you type.
        confirmed=matching.rule_confirmed_count(session, account_id=account_id)
        + split_backing.attached_automatically_count(session, account_id=account_id),
        days=days,
    )


def stale_prices(session: Session, account: Any | None = None) -> list[tuple[Any, tuple[Any, ...]]]:
    """``(account, lines)`` for every open brokerage account (by path, as
    the Holdings page lists them) whose newest holdings have a line valued
    at a stale price: ``stale_price`` of the holdings summary
    (``holdings.summary.summarize``, decision 89). Given ``account``, that
    account only (none unless it is an open brokerage account). The picture
    reads it for its items; the counts read ``_stale_accounts`` alone, the
    same accounts (tests pin the two to agree), so a summary on every page
    never builds a holdings summary."""
    from purser.holdings import summary as holdings_summary
    from purser.models import Account

    out = []
    for brokerage in session.execute(
        select(Account).where(Account.id.in_(_stale_accounts(account))).order_by(Account.path)
    ).scalars():
        lines = tuple(
            line
            for line in holdings_summary.summarize(session, brokerage).lines
            if line.stale_price
        )
        if lines:
            out.append((brokerage, lines))
    return out


def stale_count(session: Session, account: Any | None = None) -> int:
    """How many accounts ``stale_prices`` lists, in one count query."""
    stmt = select(func.count()).select_from(_stale_accounts(account).subquery())
    return int(session.scalar(stmt) or 0)


def _stale_accounts(account: Any | None) -> Any:
    """SQL: the ids of the open brokerage accounts (``account`` alone when
    given) whose newest holdings set on or before the ledger day
    (``networth.latest_holdings``) holds a row valued at a price more than
    ``price_stale_days`` old (``core.stale``): a row's stored price date, or
    for a feed row the feed values at 0 the date of the close the overlay
    values it from (``holdings.overlay``: the newest usable close on or
    before the set's date; with none the row is unpriced, not stale). A
    hand-tracked row of no shares and no cash in transit is no holding, as
    ``latest_holdings`` leaves it out. The summary's ``stale_price`` rule
    in one statement."""
    from purser import appsettings, clock
    from purser.holdings import overlay
    from purser.models import Account, HoldingsSnapshot, SecurityPrice

    today = clock.ledger_today()
    cutoff = today - timedelta(days=int(appsettings.effective().price_stale_days))
    newest = (
        select(func.max(HoldingsSnapshot.as_of))
        .where(HoldingsSnapshot.account_id == Account.id, HoldingsSnapshot.as_of <= today)
        .correlate(Account)
        .scalar_subquery()
    )

    def usable_close(since: Any = None) -> Any:
        """A close the overlay can value the row from (``FEED_VALUE_SQL``),
        dated on or before the set's date and, given ``since``, on or after it."""
        return (
            select(SecurityPrice.symbol)
            .where(
                SecurityPrice.symbol == func.upper(func.btrim(HoldingsSnapshot.symbol)),
                SecurityPrice.price_date <= HoldingsSnapshot.as_of,
                SecurityPrice.close > 0,
                SecurityPrice.close < Decimal("1e14"),
                *((SecurityPrice.price_date >= since,) if since is not None else ()),
            )
            .exists()
        )

    zero_valued = overlay.zero_valued_clause()
    no_holding = and_(
        HoldingsSnapshot.source == "manual",
        HoldingsSnapshot.quantity == 0,
        func.coalesce(HoldingsSnapshot.in_transit, 0) == 0,
    )
    stale_row = (
        select(HoldingsSnapshot.id)
        .where(
            HoldingsSnapshot.account_id == Account.id,
            HoldingsSnapshot.as_of == newest,
            ~no_holding,
            or_(
                and_(~zero_valued, HoldingsSnapshot.price_as_of < cutoff),
                and_(zero_valued, usable_close(), ~usable_close(cutoff)),
            ),
        )
        .exists()
    )
    stmt = select(Account.id).where(
        Account.type == "brokerage", Account.closed_at.is_(None), stale_row
    )
    if account is not None:
        stmt = stmt.where(Account.id == account.id)
    return stmt


def _levels(rows: Sequence[Mapping[str, Any]], *, all_levels: bool) -> list[dict[str, Any]]:
    out = []
    for level in LEVELS:
        mine = [r for r in rows if r["level"] == level.key]
        count = sum(r["count"] for r in mine)
        if all_levels or count:
            out.append(
                {
                    "key": level.key,
                    "title": level.title,
                    "help": level.help,
                    "count": count,
                    "counted": sum(r["counted"] for r in mine),
                }
            )
    return out


def summary(session: Session, *, account_ref: str | None = None) -> dict[str, Any]:
    """Counts only, for a number on every page (``GET /attention/summary``):
    ``counted`` (what the problem and decide types add up to), each level's
    ``count`` and ``counted``, and every type in order (zero counts included,
    so a client has every title and help line) with its ``count``, the
    number it adds to ``counted``, its suggestion ``kinds`` with their counts
    (in the type's order) and the ``legacy_keys`` of links issued before
    #750 that land on it; ``uncategorized_days`` is the window.
    ``account_ref`` narrows every count to one account."""
    tally = _tally(session, account_ref)
    rows = [
        {
            "key": t.key,
            "title": t.title,
            "help": t.help,
            **({"short_help": t.short_help} if t.short_help else {}),
            "level": t.level,
            "count": tally.count(t),
            "counted": tally.counted(t),
            "kinds": [{"kind": kind, "count": tally.suggestions.get(kind, 0)} for kind in t.kinds],
            "legacy_keys": legacy_keys_for(t.key),
        }
        for t in all_types(list(tally.suggestions))
    ]
    return {
        "counted": sum(r["counted"] for r in rows),
        "uncategorized_days": tally.days,
        "levels": _levels(rows, all_levels=True),
        "types": rows,
    }


# ---------------------------------------------------------------------------
# The picture
# ---------------------------------------------------------------------------


def _money(value: Any) -> str | None:
    return str(value) if value is not None else None


def _combination(found: Mapping[str, Any]) -> dict[str, Any]:
    """A supported combination (``merges.attention_items``) as an item
    shows it: the bank row, the entries with their days from it, and what
    agrees. A payee, memo or description that is empty is left out."""
    row = found["row"]
    return {
        "row": {
            "transaction_id": row["transaction_id"],
            "date": row["date"].isoformat(),
            "amount": _money(row["amount"]),
            "status": row["status"],
            **({"description": row["description"]} if row["description"] else {}),
        },
        "entries": [
            {
                "transaction_id": e["transaction_id"],
                "line": e["line"],
                "date": e["date"].isoformat(),
                **({"payee": e["payee"]} if e["payee"] else {}),
                **({"memo": e["memo"]} if e["memo"] else {}),
                "amount": _money(e["amount"]),
                "days_from_row": e["days_from_row"],
            }
            for e in found["entries"]
        ],
        "total": _money(found["total"]),
        "difference": _money(found["difference"]),
        "same_payee": found["same_payee"],
    }


def suggestion_more(
    kinds: Mapping[str, int], items: Sequence[Mapping[str, Any]], account: str | None
) -> dict[str, Any] | None:
    """The call that pages on from ``items`` in a type of suggestion
    ``kinds`` (kind -> count, in the type's order): ``list_suggestions`` for
    the first kind with items not listed, oldest first, from the offset
    where the listed ones of that kind end. Every kind after it has nothing
    listed, so it pages from offset 0. None when everything is listed."""
    listed = Counter(str(i.get("kind")) for i in items)
    for kind, count in kinds.items():
        if listed[kind] < count:
            return {
                "tool": "list_suggestions",
                "arguments": {
                    "kind": kind,
                    "sort": "oldest",
                    "offset": listed[kind],
                    **({"account": account} if account else {}),
                },
            }
    return None


def picture(
    session: Session,
    *,
    account_ref: str | None = None,
    kind: str | None = None,
    limit: int = MAX_ITEMS,
) -> dict[str, Any]:
    """The picture: ``groups``, one per type with something in it, in
    order, each with its level, its exact ``count`` and what it adds to
    ``counted``, up to ``limit`` items in the card's order, and ``more``
    (the existing tool call that pages the rest; the MCP tool drops it when
    it lists every item, and re-aims a suggestion type's at what it keeps);
    ``total`` (what the problem and decide types add up to, the summary's
    ``counted``) and ``levels`` (each level with something in it).

    ``account_ref`` narrows every type to one account, as the card's
    account filter does; ``kind`` keeps one type (``type_keys``). ``total``
    and ``levels`` always cover every type."""
    from purser import expected as expected_service
    from purser import matching, review
    from purser import suggestions as suggestions_service
    from purser.models import Account

    tally = _tally(session, account_ref)
    # The unmatched report, read once for the two types made from it.
    unmatched: list[dict[str, Any]] | None = None
    types = all_types(list(tally.suggestions))
    keys = [t.key for t in types]
    if kind is not None:
        kind = resolve_kind(kind, keys)
    limit = max(1, min(limit, MAX_ITEMS))
    account_id = tally.account_id
    account_arg = {"account": str(account_id)} if account_id is not None else {}
    every_account = session.execute(select(Account.id, Account.name, Account.path)).all()
    names = {row.id: row.name for row in every_account}
    ids_by_path = {row.path: row.id for row in every_account}
    review_summary: dict[str, Any] | None = None

    def review_accounts(field: str) -> dict[str, Any]:
        """A review type's accounts, as the card lists them: the first few
        with their count and register link, and how many there are when
        more."""
        nonlocal review_summary
        if review_summary is None:
            review_summary = review.summary(session)
        rows = [
            a
            for a in review_summary["accounts"]
            if a[field] and (account_id is None or a["account_id"] == account_id)
        ]
        out: dict[str, Any] = {
            "accounts": [
                {
                    "id": str(a["account_id"]),
                    "name": names.get(a["account_id"], a["name"]),
                    "count": int(a[field]),
                    "url": register_url(a["account_id"]),
                }
                for a in rows[:REVIEW_ACCOUNTS_SHOWN]
            ]
        }
        if len(rows) > REVIEW_ACCOUNTS_SHOWN:
            out["account_count"] = len(rows)
        return out

    rows_out = []
    groups: list[dict[str, Any]] = []
    names_for_headlines = suggestions_service.AccountNames(session)
    for t in types:
        count, counted = tally.count(t), tally.counted(t)
        rows_out.append({"level": t.level, "count": count, "counted": counted})
        if not count or (kind is not None and kind != t.key):
            continue
        group: dict[str, Any] = {
            "key": t.key,
            "title": t.title,
            "help": t.help,
            **({"short_help": t.short_help} if t.short_help else {}),
            "level": t.level,
            "count": count,
            "counted": counted,
            "url": page_url(t.key),
            "items": [],
        }
        items: list[dict[str, Any]] = group["items"]

        if t.kinds:
            # The type's kinds in its order, each oldest first, as the card
            # lists them.
            remaining = limit
            for suggestion_kind in t.kinds:
                if not tally.suggestions.get(suggestion_kind) or remaining <= 0:
                    continue
                for card in suggestions_service.list_suggestions(
                    session,
                    kind=suggestion_kind,
                    account_ref=account_ref,
                    limit=remaining,
                    sort="oldest",
                ):
                    serialized = suggestions_service.serialize(
                        session, card, names=names_for_headlines
                    )
                    items.append(
                        {
                            "id": str(card.id),
                            "kind": suggestion_kind,
                            "headline": serialized["headline"],
                            **(
                                sign_change_item(card.draft)
                                if suggestion_kind == "sign_change"
                                else {}
                            ),
                            "url": page_url(t.key, card.id),
                            "actions": actions_for(suggestion_kind, {"id": card.id}),
                        }
                    )
                    remaining -= 1
            group["kinds"] = {k: tally.suggestions.get(k, 0) for k in t.kinds}
            more = suggestion_more(group["kinds"], items, account_arg.get("account"))
            if more is not None:
                group["more"] = more

        elif t.source in (LATE_BILLS, UNMATCHED_ENTRIES):
            # Late expected rows with no proposed match and no reminder for a
            # later day, oldest first (the unmatched report's order): an
            # entry recorded after the fact is an unmatched entry, every
            # other one a late bill (``expected.attention_of``, decision 232).
            wanted = (
                expected_service.LATE_BILL
                if t.source == LATE_BILLS
                else expected_service.UNMATCHED_ENTRY
            )
            if unmatched is None:
                unmatched = matching.list_unmatched(session, direction="expected")
            bills = [
                row
                for row in unmatched
                if row["attention"] == wanted
                and (account_id is None or row["account_id"] == account_id)
            ]
            for row in bills[:limit]:
                item: dict[str, Any] = {"id": str(row["transaction_id"])}
                if row["payee"]:
                    item["payee"] = row["payee"]
                if row["description"]:
                    item["description"] = row["description"]
                item.update(
                    account=row["account_name"],
                    amount=_money(row["amount"]),
                    date=row["date"].isoformat(),
                    aging_days=row["aging_days"],
                )
                if row["amount_estimated"]:
                    item["estimated"] = True
                if row["date_estimated"]:
                    item["date_estimated"] = True
                if row["schedule_status"] == "paused":
                    item["paused"] = True
                item["url"] = page_url(t.key, row["transaction_id"])
                item["actions"] = actions_for(
                    t.source,
                    {
                        "id": row["transaction_id"],
                        "schedule_id": row["schedule_id"],
                        "flow": row["flow"],
                        "connected": row["connected"],
                        "one_time": row["one_time"],
                    },
                )
                items.append(item)
            group["more"] = {"tool": "list_unmatched", "arguments": {"direction": "expected"}}

        elif t.source == LATE_TRANSFERS:
            for transfer in tally.late_transfers[:limit]:
                account = transfer["account_id"]
                transaction = transfer["transaction_id"]
                actions = []
                if transfer["find_transaction"]:
                    if transfer["find_transaction"] == "expected":
                        actions.append(
                            {
                                "label": FIND_TRANSACTION,
                                "tool": "payment_candidates",
                                "arguments": {"transaction_id": transaction, "account": account},
                            }
                        )
                    else:
                        actions.append(
                            {
                                "label": FIND_TRANSACTION,
                                "tool": "search_transactions",
                                "arguments": {"account": account},
                            }
                        )
                actions.extend(
                    [
                        {
                            "label": "Mark cleared",
                            "tool": "mark_cleared",
                            "arguments": {
                                "transaction_id": transaction,
                                "account": account,
                                "cleared": True,
                            },
                        },
                        {
                            "label": "Transfer settings…",
                            "tool": "update_account",
                            "arguments": {"account": account},
                            "needs": ["transfer_alert_days"],
                        },
                    ]
                )
                items.append(
                    {
                        **transfer,
                        "account": transfer["account_name"],
                        "url": register_url(account, transaction=transaction),
                        "actions": actions,
                    }
                )
            group["more"] = {
                "tool": "needs_attention",
                "arguments": {"kind": LATE_TRANSFERS, **account_arg},
            }

        elif t.source in (REVIEW_UNCATEGORIZED, REVIEW_ADJUSTMENT):
            # The rows themselves, newest first, from the review batch the
            # register's filtered view shows, one reason per type.
            reason = (
                review.REASON_UNCATEGORIZED
                if t.source == REVIEW_UNCATEGORIZED
                else review.REASON_ADJUSTMENT
            )
            batch = review.batch(
                session,
                limit=limit,
                account_ref=str(account_id) if account_id is not None else None,
                reason=reason,
            )
            for row in batch["rows"]:
                row_account = ids_by_path.get(row["account"]) if row["account"] else None
                item = {"id": row["id"], "reason": row["reason"]}
                if row_account is not None:
                    item["account"] = names.get(row_account)
                item["date"] = row["date"]
                if row["payee"]:
                    item["payee"] = row["payee"]
                if row["description"]:
                    item["description"] = row["description"]
                item["amount"] = row["amount"]
                item["category"] = row["category"]
                item["url"] = (
                    register_url(row_account, transaction=row["id"])
                    if row_account is not None
                    else page_url(t.key)
                )
                item["actions"] = actions_for(REVIEW, row)
                items.append(item)
            # The type's own rows, in the same order, from after the listed ones.
            group["more"] = {
                "tool": "review_batch",
                "arguments": {
                    "limit": review.BATCH_CAP,
                    "reason": reason,
                    "offset": len(items),
                    **account_arg,
                },
            }
            if t.source == REVIEW_UNCATEGORIZED:
                group["days"] = tally.days
            group.update(
                review_accounts(
                    "uncategorized"
                    if t.source == REVIEW_UNCATEGORIZED
                    else "reconciliation_adjustments"
                )
            )

        elif t.source == BANK_CONNECTIONS:
            # The logins themselves, in connection order. No MCP tool repairs
            # a link or signs in at a bank: the person does it (url). The id
            # is opaque: neither the connection's id nor the provider's login
            # id (decision 100 withholds both from agents).
            from purser import crypto

            for login in tally.bank_logins[:limit]:
                login_id = crypto.bank_login_ref(login["connection_id"], str(login["conn_id"]))
                items.append(
                    {
                        "id": login_id,
                        "institution": login["institution"],
                        "provider": login["provider"],
                        "code": login["code"],
                        **({"action": login["action"]} if login["action"] else {}),
                        **(
                            {"account_id": str(login["account_id"])}
                            if login.get("account_id")
                            else {}
                        ),
                        "url": (
                            feed_settings_url(login["account_id"])
                            if login.get("account_id")
                            else page_url(t.key, login_id)
                        ),
                        "actions": actions_for(BANK_CONNECTIONS, {"id": login_id}),
                    }
                )

        elif t.source == RULES_TO_CLOSED:
            # One warning per rule (decision 201). The person reopens the
            # account or changes or pauses the rule: no action here.
            from purser import rules as rules_service
            from purser.api.rules import _Accounts, _render_predicate

            paths = _Accounts(session)
            closed_rules = rules_service.closed_target_rules(session, account_id=account_id)
            for rule, target in closed_rules[:limit]:
                when = _render_predicate(rule, paths)
                items.append(
                    {
                        "id": str(rule.id),
                        "rule": when,
                        "account": target.path,
                        "message": closed_target_message(when, target.path),
                        "url": f"{_base()}{RULES_PAGE_PATH}",
                        "actions": actions_for(RULES_TO_CLOSED, {"id": rule.id}),
                    }
                )

        elif t.source == SPLIT_ENTRIES:
            # One item per account: the merges the evidence supports
            # (decision 227), each a bank row and the waiting entries that
            # sum exactly to it, with what agrees; never merged by Purser.
            from purser import merges

            for found in merges.attention_items(session, account_id=account_id)[:limit]:
                combinations = found["combinations"]
                items.append(
                    {
                        "id": found["account_id"],
                        "account": found["account_name"],
                        "combinations": [
                            _combination(c) for c in combinations[:COMBINATIONS_SHOWN]
                        ],
                        **(
                            {"combination_count": len(combinations)}
                            if len(combinations) > COMBINATIONS_SHOWN
                            else {}
                        ),
                        **({"undone": len(found["undone"])} if found["undone"] else {}),
                        "url": page_url(t.key, found["account_id"]),
                        "actions": actions_for(
                            SPLIT_ENTRIES,
                            {
                                "id": found["account_id"],
                                "has_combinations": bool(combinations),
                            },
                        ),
                    }
                )
        elif t.source == UNCATEGORIZED_OTHER:
            # One item: how many rows and from when to when, and the
            # Transactions page searched to them. A row is categorized like
            # any other (update_transaction); the item's actions hide the
            # recommendation for 30 days or for good.
            other = tally.uncategorized_other
            items.append(
                {
                    "id": t.key,
                    "rows": other["count"],
                    "oldest_date": other["oldest_date"].isoformat(),
                    "newest_date": other["newest_date"].isoformat(),
                    # The search_transactions q that lists them (with account).
                    "q": other["q"],
                    "url": transactions_url(other["q"], account=account_id),
                    "actions": actions_for(UNCATEGORIZED_OTHER, {"id": t.key}),
                }
            )

        elif t.source == STALE_PRICES:
            # One item per account: its lines valued at a stale price, each
            # with the price's date and the value at that price, largest
            # first (the holdings summary's order). Recording a newer close
            # (record_price) is the decision; the url opens the holdings.
            narrowed = session.get(Account, account_id) if account_id is not None else None
            for brokerage, lines in stale_prices(session, narrowed)[:limit]:
                symbols = [line.symbol for line in lines]
                items.append(
                    {
                        "id": str(brokerage.id),
                        "account": brokerage.name,
                        "holdings": [
                            {
                                "symbol": line.symbol,
                                "price_as_of": line.price_as_of.isoformat(),
                                "value": _money(line.market_value),
                            }
                            for line in lines[:STALE_HOLDINGS_SHOWN]
                        ],
                        **(
                            {"holding_count": len(lines)}
                            if len(lines) > STALE_HOLDINGS_SHOWN
                            else {}
                        ),
                        "url": holdings_url(brokerage.id),
                        "actions": actions_for(
                            STALE_PRICES, {"id": brokerage.id, "symbols": symbols}
                        ),
                    }
                )

        elif t.source == AUTO_CONFIRMED:
            # What schedules' rules settled and what the matcher settled of
            # split entries this week, newest first. Nothing to decide (Send to
            # review and Undo are REST-only calls): no actions.
            from purser import split_backing

            done: list[tuple[Any, dict[str, Any]]] = []
            for row in matching.list_rule_confirmed(session, account_id=account_id)[:limit]:
                done.append(
                    (
                        row["decided_at"],
                        {
                            "id": str(row["match_id"]),
                            "label": row["label"],
                            "account": row["account_name"],
                            "posted_date": row["posted_date"].isoformat(),
                            "posted_amount": _money(row["posted_amount"]),
                            "variance": _money(row["variance"]),
                            "url": page_url(t.key, row["match_id"]),
                            "actions": actions_for(AUTO_CONFIRMED, {"id": row["match_id"]}),
                        },
                    )
                )
            for attach in split_backing.list_attached_automatically(session, account_id=account_id)[
                :limit
            ]:
                done.append(
                    (
                        attach["decided_at"],
                        {
                            "id": str(attach["suggestion_id"]),
                            "kind": "split_backing",
                            "label": attach["label"],
                            "account": attach["account_name"],
                            "posted_date": attach["posted_date"].isoformat(),
                            "posted_amount": _money(attach["posted_amount"]),
                            "url": page_url(t.key, attach["suggestion_id"]),
                            "actions": actions_for(AUTO_CONFIRMED, {"id": attach["suggestion_id"]}),
                        },
                    )
                )
            done.sort(key=lambda pair: pair[0], reverse=True)
            items.extend(item for _, item in done[:limit])

        groups.append(group)

    return {
        "total": sum(r["counted"] for r in rows_out),
        "levels": _levels(rows_out, all_levels=False),
        "groups": groups,
        # The type ``kind`` named (an old group key resolved), for the headline.
        "kind": kind,
    }


# The fields of an item a call can withhold (payees, descriptions, single
# amounts, and the headlines that quote them; a split entries item's
# combinations, whose evidence is those): what ``details`` returns.
DETAIL_FIELDS = (
    "headline",
    "payee",
    "description",
    "amount",
    "label",
    "posted_amount",
    "variance",
    "combinations",
)
DETAILS_MAX = 50


def details(
    session: Session, ids: Sequence[str], *, account_ref: str | None = None
) -> list[dict[str, Any]]:
    """The withholdable fields of the items ``ids`` names (issue #720,
    decision 149): what the attention widget draws for the person when its
    tool was called with ``withhold``. Read from the same picture, at most
    ``MAX_ITEMS`` per group, so a field is exactly what ``needs_attention``
    would have shown; an id that is no item of it is left out."""
    if len(ids) > DETAILS_MAX:
        raise LedgerError(f"details takes at most {DETAILS_MAX} ids")
    wanted = {str(i) for i in ids}
    if not wanted:
        return []
    out: dict[str, dict[str, Any]] = {}
    for group in picture(session, account_ref=account_ref, limit=MAX_ITEMS)["groups"]:
        for item in group["items"]:
            if item["id"] in wanted and item["id"] not in out:
                out[item["id"]] = {
                    "id": item["id"],
                    **{k: item[k] for k in DETAIL_FIELDS if k in item},
                }
    return [out[i] for i in dict.fromkeys(str(i) for i in ids) if i in out]
