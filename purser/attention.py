"""What needs the person's attention: the Dashboard card's picture as data
(issue #719, DESIGN §10, decision 148).

The Dashboard's "Needs attention" card is assembled in the browser from
several reads: the suggestions inbox by kind (``GET /suggestions/counts``
and one page per kind, oldest first), late bills (``GET
/matching/unmatched`` rows past their date with no proposed match), what
schedules' rules confirmed automatically this week, and the transactions
that need review. ``picture`` assembles the same picture from the same
services, in the card's order and with its titles, so an agent gets it in
one read. Nothing here detects or generates anything.

Every item carries a ``url`` (an absolute link into the admin UI that opens
that item, carrying ids only) and ``actions``: the decisions it accepts, each
a ready-made call of an existing MCP tool, ``{label, tool, arguments}`` plus
``needs`` when the person still has to supply a value. ``actions_for`` is the
one place that decides them, so other surfaces can reuse it. Labels are
fixed phrases, the words the admin UI's buttons use; they never carry a
payee, a description or an amount.

A suggestion kind this module does not know (a kind added later) degrades
safely: its group is listed after the known ones with a title made from the
kind, its items keep their headline and url, and they carry no actions.
Giving a new kind actions is one entry in ``SUGGESTION_ACTIONS`` (and its
title in ``SUGGESTION_GROUPS``).
"""

import uuid
from collections.abc import Mapping, Sequence
from typing import Any, NotRequired, TypedDict
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser.config import get_settings
from purser.ledger import LedgerError

LATE_BILLS = "late_bills"
AUTO_CONFIRMED = "auto_confirmed"
REVIEW = "review"

# The Dashboard's suggestion groups, in its order, with its titles
# (frontend/src/components/NeedsAttention.tsx `groups`).
SUGGESTION_GROUPS: tuple[tuple[str, str], ...] = (
    ("match", "Confirm scheduled transactions"),
    ("price_change", "Price changes"),
    ("transfer_pair", "Possible transfers"),
    ("split", "Split like last time"),
    ("schedule", "Suggested scheduled transactions"),
    ("transfer_link", "Transfer rules"),
    ("trade_rule", "Securities trade rules"),
)
LATE_BILLS_TITLE = "Scheduled transactions not seen"
AUTO_CONFIRMED_TITLE = "Confirmed automatically"
REVIEW_TITLE = "Transactions that need review"

# Per group, at most this many items are read; the MCP tool's ``limit``.
MAX_ITEMS = 10
# The review group names at most this many accounts (the Dashboard lists
# each account with rows to review, by name).
REVIEW_ACCOUNTS_SHOWN = 3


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
    "match": (("Confirm", _ACCEPT), ("Not this one", _REJECT)),
    "price_change": (("Update the schedule", _ACCEPT), ("Dismiss", _REJECT)),
    "transfer_pair": (
        ("Link as transfer", _ACCEPT),
        ("Snooze 30d", _SNOOZE),
        ("Not a transfer", _REJECT),
    ),
    "split": (
        ("Split like this", _ACCEPT),
        ("Snooze 30d", _SNOOZE),
        ("Reject this one", _REJECT),
        ("Never for this payee", _NEVER),
    ),
    "schedule": (
        ("Create scheduled transaction", _ACCEPT),
        ("Snooze 30d", _SNOOZE),
        ("Reject this one", _REJECT),
        ("Never for this payee", _NEVER),
    ),
    "transfer_link": (
        ("Create draft rule", _ACCEPT),
        ("Snooze 30d", _SNOOZE),
        ("Reject this one", _REJECT),
        ("Never for this pair", _NEVER),
    ),
    "trade_rule": (
        ("Create draft rule", _ACCEPT),
        ("Snooze 30d", _SNOOZE),
        ("Reject this one", _REJECT),
        ("Never for this account", _NEVER),
    ),
}
# A late bill: the account register's buttons on an expected occurrence,
# where the item's url leads (Mark paid needs the bank row that paid it).
MARK_PAID = "Mark paid"
SKIP = "Skip"
# A transaction that needs review: give it a category (both reasons), or
# accept a reconciliation adjustment as it is (the register's Accept…).
SET_CATEGORY = "Set category"
ACCEPT_ADJUSTMENT = "Accept"

# Every label an action can carry: the fixed set (tests pin it).
LABELS: frozenset[str] = frozenset(
    {label for buttons in SUGGESTION_ACTIONS.values() for label, _ in buttons}
    | {MARK_PAID, SKIP, SET_CATEGORY, ACCEPT_ADJUSTMENT}
)


def actions_for(group: str, item: Mapping[str, Any]) -> list[Action]:
    """The decisions an item accepts — the one function that decides them.

    ``group`` is a suggestion kind or ``late_bills`` / ``review`` /
    ``auto_confirmed``; ``item`` carries the ids the calls need: ``id``
    always, ``schedule_id`` for a late bill, ``reason`` and ``category``
    for a review row. A kind or group with no mapping gets no actions."""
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
    if group == LATE_BILLS:
        actions = [
            Action(
                label=MARK_PAID,
                tool="match",
                arguments={"expected_id": item_id},
                needs=["posted_id"],
            )
        ]
        # skip_instance takes schedule occurrences only; a one-off expected
        # row is marked paid or edited in its register.
        if item.get("schedule_id"):
            actions.append(
                Action(label=SKIP, tool="skip_instance", arguments={"transaction_id": item_id})
            )
        return actions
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
    return []


# ---------------------------------------------------------------------------
# Links (carry ids only)
# ---------------------------------------------------------------------------


def _base() -> str:
    return get_settings().public_url.rstrip("/")


def dashboard_url(group: str, card: object | None = None) -> str:
    """The Dashboard with ``group`` expanded and, given ``card``, that card
    scrolled into view (``/?attention=<group>&card=<id>``)."""
    query = [("attention", group)] + ([("card", str(card))] if card is not None else [])
    return f"{_base()}/?{urlencode(query)}"


def register_url(
    account_id: object, *, transaction: object | None = None, status: str | None = None
) -> str:
    """An account register filtered to the rows that need review (or to an
    agent's pending rows with ``status='pending'``), with ``transaction``
    scrolled into view: ``/?attention=review&account=<id>[&transaction=<id>]``,
    which the Dashboard forwards to the register. The link lands on ``/``
    because a browser that loads ``/accounts/<id>`` directly reaches the REST
    route of that path, not the admin UI (only in-app navigation reaches the
    register's own path)."""
    query = [("attention", REVIEW), ("account", str(account_id))]
    if transaction is not None:
        query.append(("transaction", str(transaction)))
    if status:
        query.append(("status", status))
    return f"{_base()}/?{urlencode(query)}"


# ---------------------------------------------------------------------------
# The picture
# ---------------------------------------------------------------------------


def group_keys() -> list[str]:
    """Every group ``kind`` may name, in the card's order."""
    from purser import suggestions

    known = [kind for kind, _ in SUGGESTION_GROUPS]
    return [
        LATE_BILLS,
        *known,
        *(k for k in suggestions.KINDS if k not in known),
        AUTO_CONFIRMED,
        REVIEW,
    ]


def _title(kind: str) -> str:
    """A suggestion group's Dashboard title; a kind it does not know reads
    as its words ("price_change" -> "Price change")."""
    for known, title in SUGGESTION_GROUPS:
        if known == kind:
            return title
    words = kind.replace("_", " ").strip()
    return words[:1].upper() + words[1:]


def _money(value: Any) -> str | None:
    return str(value) if value is not None else None


def picture(
    session: Session,
    *,
    account_ref: str | None = None,
    kind: str | None = None,
    limit: int = MAX_ITEMS,
) -> dict[str, Any]:
    """The card's picture: ``groups`` in its order (only those with
    something to show, as the card hides empty ones), each with its exact
    ``count``, up to ``limit`` items in the card's order, and ``more`` (the
    existing tool call that pages the rest) when items are left out;
    ``total`` (items that wait for a decision: late bills, suggestions and
    transactions that need review) and ``agent_pending`` (an agent's pending
    rows, a separate count as on the card).

    ``account_ref`` narrows every group to one account, as the card's
    account filter does; ``kind`` keeps one group (``group_keys``)."""
    from purser import ledger as ledger_service
    from purser import matching, review
    from purser import suggestions as suggestions_service
    from purser.models import Account

    keys = group_keys()
    if kind is not None and kind not in keys:
        raise LedgerError(f"kind must be one of {', '.join(keys)}")
    limit = max(1, min(limit, MAX_ITEMS))
    account = ledger_service.resolve_account(session, account_ref) if account_ref else None
    account_id = account.id if account is not None else None
    account_arg = {"account": str(account_id)} if account_id is not None else {}
    every_account = session.execute(select(Account.id, Account.name, Account.path)).all()
    names = {row.id: row.name for row in every_account}
    ids_by_path = {row.path: row.id for row in every_account}

    def wanted(key: str) -> bool:
        return kind is None or kind == key

    groups: list[dict[str, Any]] = []

    # Late bills: expected rows past their date with no proposed match,
    # oldest first (the unmatched report's order). Counted whatever ``kind``
    # keeps, like the suggestions and the review rows: ``total`` always
    # covers every group.
    bills = [
        row
        for row in matching.list_unmatched(session, direction="expected")
        if row["aging_days"] > 0
        and not row["has_proposed_match"]
        and (account_id is None or row["account_id"] == account_id)
    ]
    late_count = len(bills)
    if bills and wanted(LATE_BILLS):
        items = []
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
            if row["amount_estimated"] or row["date_estimated"]:
                item["estimated"] = True
            if row["schedule_status"] == "paused":
                item["paused"] = True
            item["url"] = dashboard_url(LATE_BILLS, row["transaction_id"])
            item["actions"] = actions_for(
                LATE_BILLS,
                {"id": row["transaction_id"], "schedule_id": row["schedule_id"]},
            )
            items.append(item)
        groups.append(
            _group(
                LATE_BILLS_TITLE,
                LATE_BILLS,
                late_count,
                items,
                more={"tool": "list_unmatched", "arguments": {"direction": "expected"}},
            )
        )

    # The suggestion groups: the card's kinds in its order, then any kind
    # it does not know yet; each page oldest first, as the card lists them.
    counts = suggestions_service.open_counts(session, account_ref=account_ref)
    known = [k for k, _ in SUGGESTION_GROUPS]
    ordered = [*known, *(k for k in counts if k not in known)]
    names_for_headlines = suggestions_service.AccountNames(session)
    for suggestion_kind in ordered:
        count = counts.get(suggestion_kind, 0)
        if not count or not wanted(suggestion_kind):
            continue
        rows = suggestions_service.list_suggestions(
            session,
            kind=suggestion_kind,
            account_ref=account_ref,
            limit=limit,
            sort="oldest",
        )
        items = []
        for card in rows:
            serialized = suggestions_service.serialize(session, card, names=names_for_headlines)
            items.append(
                {
                    "id": str(card.id),
                    "headline": serialized["headline"],
                    "url": dashboard_url(suggestion_kind, card.id),
                    "actions": actions_for(suggestion_kind, {"id": card.id}),
                }
            )
        groups.append(
            _group(
                _title(suggestion_kind),
                suggestion_kind,
                count,
                items,
                more={
                    "tool": "list_suggestions",
                    "arguments": {
                        "kind": suggestion_kind,
                        "sort": "oldest",
                        "offset": len(items),
                        **account_arg,
                    },
                },
            )
        )

    # Confirmed automatically: what schedules' rules settled this week,
    # newest first. Nothing to decide (Send to review is a REST-only call),
    # so these count toward nothing and carry no actions.
    if wanted(AUTO_CONFIRMED):
        confirmed = matching.list_rule_confirmed(session, account_id=account_id)
        if confirmed:
            groups.append(
                _group(
                    AUTO_CONFIRMED_TITLE,
                    AUTO_CONFIRMED,
                    len(confirmed),
                    [
                        {
                            "id": str(row["match_id"]),
                            "label": row["label"],
                            "account": row["account_name"],
                            "posted_date": row["posted_date"].isoformat(),
                            "posted_amount": _money(row["posted_amount"]),
                            "variance": _money(row["variance"]),
                            "url": dashboard_url(AUTO_CONFIRMED, row["match_id"]),
                            "actions": actions_for(AUTO_CONFIRMED, {"id": row["match_id"]}),
                        }
                        for row in confirmed[:limit]
                    ],
                    more=None,
                )
            )

    # Transactions that need review: the card's counts (one account's when
    # filtered) and its per-account list, plus the rows themselves, newest
    # first, from the review batch the register's filtered view shows.
    summary = review.summary(session)
    accounts = [
        a for a in summary["accounts"] if account_id is None or a["account_id"] == account_id
    ]
    block: Mapping[str, Any] | None = (
        (accounts[0] if accounts else None) if account_id is not None else summary
    )
    review_total = int(block["total"]) if block else 0
    agent_pending = int(block["agent_pending"]) if block else 0
    if (review_total or agent_pending) and wanted(REVIEW):
        batch = (
            review.batch(session, limit=limit, account_ref=str(account_id))
            if account_id is not None
            else review.batch(session, limit=limit)
            if review_total
            else {"rows": []}
        )
        items = []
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
                else dashboard_url(REVIEW)
            )
            item["actions"] = actions_for(REVIEW, row)
            items.append(item)
        group = _group(
            REVIEW_TITLE,
            REVIEW,
            review_total,
            items,
            more={"tool": "review_batch", "arguments": {"limit": review.BATCH_CAP, **account_arg}},
        )
        group["by_reason"] = {
            "uncategorized": int(block["uncategorized"]) if block else 0,
            "reconciliation_adjustments": int(block["reconciliation_adjustments"]) if block else 0,
        }
        group["agent_pending"] = agent_pending
        group["accounts"] = [_review_account(a, names) for a in accounts[:REVIEW_ACCOUNTS_SHOWN]]
        if len(accounts) > REVIEW_ACCOUNTS_SHOWN:
            group["account_count"] = len(accounts)
        groups.append(group)

    suggestions_total = sum(counts.values())
    return {
        "total": late_count + suggestions_total + review_total,
        "agent_pending": agent_pending,
        "groups": groups,
    }


def _group(
    title: str,
    key: str,
    count: int,
    items: Sequence[dict[str, Any]],
    *,
    more: dict[str, Any] | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "key": key,
        "title": title,
        "count": count,
        "url": dashboard_url(key),
        "items": list(items),
    }
    if more is not None:
        out["more"] = more
    return out


def _review_account(row: Mapping[str, Any], names: Mapping[uuid.UUID, str]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(row["account_id"]),
        "name": names.get(row["account_id"], row["name"]),
        "count": int(row["total"]),
    }
    if row["total"]:
        out["url"] = register_url(row["account_id"])
    if row["agent_pending"]:
        out["agent_pending"] = int(row["agent_pending"])
        out["proposals_url"] = register_url(row["account_id"], status="pending")
    return out


# The fields of an item a call can withhold (payees, descriptions, single
# amounts, and the headlines that quote them): what ``details`` returns.
DETAIL_FIELDS = (
    "headline",
    "payee",
    "description",
    "amount",
    "label",
    "posted_amount",
    "variance",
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
