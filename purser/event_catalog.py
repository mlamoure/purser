"""The MCP Events catalog (issue #721, decision 150).

The event types an agent can subscribe to through the MCP Events extension
(``purser/mcp/events.py``): what a person would ask their agent to watch.
Each type is ONE declaration below — its description, the JSON Schema of its
payload (``data``), the filters a subscription may pass (applied on the
server before delivery), which payload keys are single amounts (withheld
when a subscription asks), and how its payload is built from a stored event.

Payloads are for triage: ids, account and category paths, dates, codes, and
amounts unless the subscription withholds them. Never a payee name, a
description or a free-text bank message: the agent fetches detail with the
tools (``get_transaction``, ``list_schedules``, ``list_suggestions``...).
They are a projection of the stored event, built when the event is served,
not the stored payload itself; ``GET /events`` and the admin webhooks keep
the stored shape unchanged. A projection that looks a row up (a
transaction's account, a schedule's category) reads it as it is when the
event is served; a row removed since serves nulls.

Adding an event type: append one ``EventType`` to ``CATALOG`` and a case to
``tests/test_event_catalog.py`` that emits a real one. Evolve schemas
additively (new optional keys only) for the life of a name.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import hand_entries, privacy
from purser import suggestions as suggestion_kinds
from purser.models import Account, Event, Match, Posting, Schedule, Transaction

# -- schema fragments -------------------------------------------------------

DECIMAL_PATTERN = r"^-?\d+(\.\d+)?$"
UUID_S: dict[str, Any] = {"type": "string", "format": "uuid"}
UUID_N: dict[str, Any] = {"type": ["string", "null"], "format": "uuid"}
PATH_S: dict[str, Any] = {"type": "string", "description": "An account or category path."}
PATH_N: dict[str, Any] = {
    "type": ["string", "null"],
    "description": "An account or category path; null when there is none.",
}
DATE_S: dict[str, Any] = {"type": "string", "format": "date"}
DATE_N: dict[str, Any] = {"type": ["string", "null"], "format": "date"}
DEC_S: dict[str, Any] = {"type": "string", "pattern": DECIMAL_PATTERN, "description": "Decimal."}
DEC_N: dict[str, Any] = {"type": ["string", "null"], "pattern": DECIMAL_PATTERN}
STR_S: dict[str, Any] = {"type": "string"}
STR_N: dict[str, Any] = {"type": ["string", "null"]}
INT_S: dict[str, Any] = {"type": "integer"}
INT_N: dict[str, Any] = {"type": ["integer", "null"]}

WITHHOLD_ARG: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string", "enum": list(privacy.WITHHOLDABLE)},
    "uniqueItems": True,
    "description": (
        "Fields to leave out of every delivered payload: amount (single amounts; "
        "balances and totals stay). Payloads never carry payee names or descriptions, "
        "so payee and description are accepted and leave nothing out."
    ),
}
WITHHELD_KEY: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Present when the subscription withheld fields: the fields left out.",
}


# -- filters ----------------------------------------------------------------


@dataclass(frozen=True)
class Filter:
    """One subscription argument that narrows the stream. ``matches`` sees
    the projected payload (before withholding) and the argument's value."""

    name: str
    schema: dict[str, Any]
    matches: Callable[[dict[str, Any], Any], bool]
    # The payload keys it reads, so an admin webhook's filters (#1014) read
    # the same fact an agent's subscription does.
    keys: tuple[str, ...] = ()


def _under(value: Any, path: str) -> bool:
    return isinstance(value, str) and (value == path or value.startswith(path + "."))


def account_filter(*keys: str) -> Filter:
    """``account``: the payload's account (or any of ``keys``) is that path
    or beneath it."""
    keys = keys or ("account",)
    return Filter(
        name="account",
        schema={
            "type": "string",
            "minLength": 1,
            "description": "Only events for this account path or an account beneath it "
            "(assets.checking, liabilities).",
        },
        matches=lambda data, arg: any(_under(data.get(k), arg) for k in keys),
        keys=keys,
    )


def category_filter(key: str = "category") -> Filter:
    return Filter(
        name="category",
        schema={
            "type": "string",
            "minLength": 1,
            "description": "Only events for this category path or one beneath it "
            "(expenses.dining).",
        },
        matches=lambda data, arg: _under(data.get(key), arg),
        keys=(key,),
    )


def _abs_at_least(value: Any, floor: str) -> bool:
    try:
        return value is not None and abs(Decimal(str(value))) >= Decimal(floor)
    except InvalidOperation:
        return False


def min_amount_filter(key: str, what: str) -> Filter:
    return Filter(
        name="min_amount",
        schema={
            "type": "string",
            "pattern": r"^\d+(\.\d+)?$",
            "description": f"Only events whose {what} is at least this much, either sign "
            '(a decimal string, "100.00").',
        },
        matches=lambda data, arg: _abs_at_least(data.get(key), arg),
        keys=(key,),
    )


def enum_filter(name: str, key: str, values: tuple[str, ...], what: str) -> Filter:
    return Filter(
        name=name,
        schema={"type": "string", "enum": list(values), "description": f"Only this {what}."},
        matches=lambda data, arg: data.get(key) == arg,
        keys=(key,),
    )


# -- the event type ---------------------------------------------------------

Projection = Callable[[Session, Event], dict[str, Any]]


@dataclass(frozen=True)
class EventType:
    name: str
    description: str
    properties: dict[str, dict[str, Any]]
    project: Projection
    required: tuple[str, ...] = ()
    filters: tuple[Filter, ...] = ()
    # Payload keys that are single amounts: withheld with "amount".
    amounts: tuple[str, ...] = ()
    # Decimal payload keys kept under "amount" on purpose: aggregates (a
    # balance, a total, a budget line's figures) and figures that are not
    # money (a ratio, a score). tests/test_event_catalog.py fails on a
    # decimal key in neither, so a new type's amount cannot go out
    # undeclared (#627 release review M1).
    kept: tuple[str, ...] = ()
    delivery: tuple[str, ...] = field(default=("poll", "webhook"))

    @property
    def emits(self) -> privacy.Emits:
        return privacy.Emits(amount=self.amounts)

    def input_schema(self) -> dict[str, Any]:
        props = {f.name: f.schema for f in self.filters}
        props["withhold"] = WITHHOLD_ARG
        return {"type": "object", "properties": props, "additionalProperties": False}

    def payload_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {**self.properties, "withheld": WITHHELD_KEY},
            # A withheld amount is left out, so amounts are never required.
            "required": [k for k in self.required if k not in self.amounts],
            "additionalProperties": False,
        }

    def descriptor(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "delivery": list(self.delivery),
            "inputSchema": self.input_schema(),
            "payloadSchema": self.payload_schema(),
        }

    def matches(self, data: dict[str, Any], arguments: dict[str, Any]) -> bool:
        return all(f.matches(data, arguments[f.name]) for f in self.filters if f.name in arguments)


# -- lookups the projections share --------------------------------------------


def _uuid(value: Any) -> str | None:
    return str(value) if value is not None else None


def _amount(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def tx_facts(session: Session, tx_id: uuid.UUID | None) -> dict[str, Any]:
    """A transaction's account (the real leg money left, for a transfer),
    counterparty account, category (when it has exactly one) and that leg's
    amount, as the ledger holds them now; nulls when the row is gone."""
    out: dict[str, Any] = {
        "account": None,
        "counterparty_account": None,
        "category": None,
        "amount": None,
        "currency": None,
    }
    if tx_id is None:
        return out
    rows = session.execute(
        select(Posting.amount, Posting.currency, Account.path, Account.is_virtual)
        .join(Account, Account.id == Posting.account_id)
        .where(Posting.transaction_id == tx_id)
        .order_by(Posting.amount, Account.path)
    ).all()
    real = [r for r in rows if not r.is_virtual]
    virtual = [r for r in rows if r.is_virtual]
    if real:
        out["account"] = str(real[0].path)
        out["amount"] = _amount(real[0].amount)
        out["currency"] = real[0].currency
        if len(real) > 1:
            out["counterparty_account"] = str(real[1].path)
    if len(virtual) == 1:
        out["category"] = str(virtual[0].path)
    return out


def _account_path(session: Session, account_id: uuid.UUID | None) -> str | None:
    if account_id is None:
        return None
    account = session.get(Account, account_id)
    return str(account.path) if account is not None else None


# -- projections --------------------------------------------------------------


def _bill_late(session: Session, event: Event) -> dict[str, Any]:
    p = event.payload
    facts = tx_facts(session, event.entity_id)
    tx = session.get(Transaction, event.entity_id) if event.entity_id else None
    return {
        "transaction_id": _uuid(event.entity_id),
        "schedule_id": _uuid(tx.schedule_id) if tx is not None else None,
        "account": facts["account"],
        "category": facts["category"],
        "date": p.get("date"),
        "aging_days": p.get("aging_days"),
        "amount": facts["amount"] if facts["amount"] is not None else p.get("amount"),
    }


def _forecast_shortfall(session: Session, event: Event) -> dict[str, Any]:
    p = event.payload
    return {
        "account_id": _uuid(event.entity_id),
        "account": p.get("account"),
        "date": p.get("date"),
        "low": p.get("low"),
        "min_balance": p.get("min_balance"),
        **({"threshold_kind": p["threshold_kind"]} if "threshold_kind" in p else {}),
    }


def _budget_threshold(session: Session, event: Event) -> dict[str, Any]:
    p = event.payload
    keys = ("category", "period", "level", "budget", "actual", "scheduled_remaining")
    return {"budget_id": p.get("budget_id") or _uuid(event.entity_id)} | {k: p.get(k) for k in keys}


def _feed_auth_required(session: Session, event: Event) -> dict[str, Any]:
    from purser.feed.inventory import login_action
    from purser.models import Connection

    p = event.payload
    connection = session.get(Connection, event.entity_id) if event.entity_id else None
    provider = connection.provider if connection is not None else None
    return {
        "connection_id": _uuid(event.entity_id),
        "institution": p.get("institution"),
        "code": p.get("code"),
        "provider": provider,
        "action": login_action(provider, p.get("code")) if provider else None,
    }


def _feed_stale(session: Session, event: Event) -> dict[str, Any]:
    p = event.payload
    return {
        "connection_id": _uuid(event.entity_id),
        "account": p.get("account"),
        "institution": p.get("institution"),
        "balance_date": p.get("balance_date"),
        "stale_days": p.get("stale_days"),
    }


def _balance_drift(session: Session, event: Event) -> dict[str, Any]:
    p = event.payload
    out = {
        "account_id": _uuid(event.entity_id),
        "account": p.get("account"),
        "currency": p.get("currency"),
        "reported": p.get("reported"),
        "ledger_posted": p.get("ledger_posted"),
        "ledger_pending": p.get("ledger_pending"),
        "delta": p.get("delta"),
        "mode": p.get("mode"),
        "balance_date": p.get("balance_date"),
    }
    if p.get("basis_pinned") is True:
        out["basis_pinned"] = True
    return out


def _feed_sign_changed(session: Session, event: Event) -> dict[str, Any]:
    p = event.payload
    return {
        "account_id": _uuid(event.entity_id),
        "account": p.get("account"),
        "count": p.get("count"),
        "skipped": p.get("skipped"),
        "imported": p.get("imported"),
        "first_date": p.get("first_date"),
        "last_date": p.get("last_date"),
        "suggestion_id": p.get("suggestion_id"),
    }


def _suggestion_created(session: Session, event: Event) -> dict[str, Any]:
    p = event.payload
    amount = p.get("amount") if p.get("amount") is not None else p.get("posted_amount")
    return {
        "suggestion_id": _uuid(event.entity_id),
        "kind": p.get("kind"),
        "source": p.get("source"),
        "account": p.get("account"),
        "counterparty_account": p.get("counterparty_account"),
        "amount": amount,
        "expected_date": p.get("expected_date"),
        "transaction_id": p.get("transaction_id"),
        "template_id": p.get("template_id"),
        "confidence": p.get("confidence"),
    }


def _recurring_price_changed(session: Session, event: Event) -> dict[str, Any]:
    p = event.payload
    schedule = session.get(Schedule, event.entity_id) if event.entity_id else None
    return {
        "schedule_id": p.get("schedule_id") or _uuid(event.entity_id),
        "match_id": p.get("match_id"),
        "account": _account_path(session, schedule.account_id) if schedule else None,
        "category": str(schedule.category_path)
        if schedule is not None and schedule.category_path
        else None,
        "old_estimate": p.get("old_estimate"),
        "new_estimate": p.get("new_estimate"),
        "delta": p.get("delta"),
        # A fixed amount updated to a new price (decision 197).
        "fixed": p.get("fixed") is True,
    }


def _variance_threshold(session: Session, event: Event) -> dict[str, Any]:
    p = event.payload
    match = session.get(Match, event.entity_id) if event.entity_id else None
    facts = tx_facts(session, match.expected_id if match is not None else None)
    return {
        "match_id": _uuid(event.entity_id),
        "expected_id": _uuid(match.expected_id) if match is not None else None,
        "posted_id": _uuid(match.posted_id) if match is not None else None,
        "account": facts["account"],
        "category": facts["category"],
        "expected_amount": p.get("expected_amount"),
        "variance": p.get("variance"),
        "ratio": p.get("ratio"),
    }


def _asset_stale(session: Session, event: Event) -> dict[str, Any]:
    p = event.payload
    return {
        "account_id": _uuid(event.entity_id),
        "account": p.get("account"),
        "last_valued": p.get("last_valued"),
        "revalue_after_days": p.get("revalue_after_days"),
    }


def _transaction_posted(session: Session, event: Event) -> dict[str, Any]:
    facts = tx_facts(session, event.entity_id)
    return {
        "transaction_id": _uuid(event.entity_id),
        "date": event.payload.get("date"),
        "account": facts["account"],
        "counterparty_account": facts["counterparty_account"],
        "category": facts["category"],
        "amount": facts["amount"],
        "currency": facts["currency"],
    }


def _transaction_voided(session: Session, event: Event) -> dict[str, Any]:
    # The original keeps its postings (a posted one stays posted, netted by
    # its reversal; a pending one turned void), so its facts are the void's.
    facts = tx_facts(session, event.entity_id)
    return {
        "transaction_id": _uuid(event.entity_id),
        "voided_id": event.payload.get("voided_id"),
        "void_id": event.payload.get("void_id"),
        "prior_status": event.payload.get("prior_status"),
        "date": event.payload.get("date"),
        "account": facts["account"],
        "category": facts["category"],
        "amount": facts["amount"],
    }


def _transaction_restored(session: Session, event: Event) -> dict[str, Any]:
    facts = tx_facts(session, event.entity_id)
    return {
        "transaction_id": _uuid(event.entity_id),
        "original_id": event.payload.get("original_id"),
        "void_id": event.payload.get("void_id"),
        "prior_status": event.payload.get("prior_status"),
        "date": event.payload.get("date"),
        "account": facts["account"],
        "category": facts["category"],
        "amount": facts["amount"],
    }


# -- the catalog --------------------------------------------------------------


def _agent_request_queued(_session: Session, event: Event) -> dict[str, Any]:
    return {key: event.payload[key] for key in ("request_id", "mode", "kinds", "follow_up")}


def _agent_request_answered(_session: Session, event: Event) -> dict[str, Any]:
    return {
        key: event.payload[key] for key in ("request_id", "mode", "outcome", "reported_changes")
    }


SUGGESTION_KINDS: tuple[str, ...] = suggestion_kinds.KINDS
BUDGET_LEVELS = ("projected_over", "over")

_LOAN_CHANGE_PROPERTIES = {
    "account": PATH_S,
    "account_id": UUID_S,
    "operation": {"type": "string", "enum": ["set", "delete"]},
}


def _loan_changed(_session: Session, event: Event) -> dict[str, Any]:
    payload = event.payload
    return {
        key: payload[key] for key in (*_LOAN_CHANGE_PROPERTIES, "effective_on") if key in payload
    }


CATALOG: tuple[EventType, ...] = (
    EventType(
        name="loan.terms_set",
        description="Terms for a loan were set or removed.",
        properties=_LOAN_CHANGE_PROPERTIES,
        required=("account", "account_id", "operation"),
        project=_loan_changed,
        filters=(account_filter(),),
    ),
    EventType(
        name="loan.rate_changed",
        description="A dated rate change for a loan was recorded or removed.",
        properties={**_LOAN_CHANGE_PROPERTIES, "effective_on": DATE_S},
        required=("account", "account_id", "operation", "effective_on"),
        project=_loan_changed,
        filters=(account_filter(),),
    ),
    EventType(
        name="agent_request.queued",
        description="A request from the Purser UI is waiting for an agent.",
        properties={
            "request_id": UUID_S,
            "mode": {"enum": ["question", "change"], "type": "string"},
            "kinds": {
                "type": "array",
                "items": {
                    "enum": [
                        "transaction",
                        "account",
                        "budget_line",
                        "schedule_item",
                        "chart",
                        "page",
                    ],
                    "type": "string",
                },
            },
            "follow_up": {"type": "boolean"},
        },
        required=("request_id", "mode", "kinds", "follow_up"),
        project=_agent_request_queued,
    ),
    EventType(
        name="agent_request.answered",
        description="An agent finished a claim with an answer.",
        properties={
            "request_id": UUID_S,
            "mode": {"enum": ["question", "change"], "type": "string"},
            "outcome": {"enum": ["answered", "could_not"], "type": "string"},
            "reported_changes": {"type": "integer", "minimum": 0},
        },
        required=("request_id", "mode", "outcome", "reported_changes"),
        project=_agent_request_answered,
    ),
    EventType(
        name="bill.late",
        description="An expected bill or payment passed its date without a matching bank "
        "row; a purchase entered by hand after the fact waits the household's entry match "
        f"window plus {hand_entries.HAND_ENTRY_LAG_DAYS} days past its date first "
        "(checked every two minutes; once per transaction).",
        properties={
            "transaction_id": UUID_N,
            "schedule_id": UUID_N,
            "account": PATH_N,
            "category": PATH_N,
            "date": DATE_S,
            "aging_days": INT_S,
            "amount": DEC_N,
        },
        required=("transaction_id", "account", "category", "date", "aging_days"),
        project=_bill_late,
        filters=(account_filter(), category_filter(), min_amount_filter("amount", "amount")),
        amounts=("amount",),
    ),
    EventType(
        name="forecast.shortfall",
        description="The nightly forecast (07:15 UTC) projects a balance below its minimum "
        "or an amount owed above its credit limit within 30 days; once per account and first "
        "breach date.",
        properties={
            "account_id": UUID_S,
            "account": PATH_S,
            "date": DATE_S,
            "low": DEC_S,
            "min_balance": DEC_S,
            "threshold_kind": {"type": "string", "enum": ["minimum_balance", "credit_limit"]},
        },
        required=("account_id", "account", "date", "low", "min_balance"),
        project=_forecast_shortfall,
        filters=(account_filter(),),
        amounts=("min_balance",),
        kept=("low",),
    ),
    EventType(
        name="budget.threshold",
        description="A line of the active budget is over, or projected over (the daily check "
        "at 07:25 UTC); once per category, period and level.",
        properties={
            "budget_id": UUID_S,
            "category": PATH_S,
            "period": STR_S,
            "level": {"type": "string", "enum": list(BUDGET_LEVELS)},
            "budget": DEC_S,
            "actual": DEC_S,
            "scheduled_remaining": DEC_S,
        },
        required=(
            "budget_id",
            "category",
            "period",
            "level",
            "budget",
            "actual",
            "scheduled_remaining",
        ),
        project=_budget_threshold,
        filters=(
            category_filter(),
            enum_filter("level", "level", BUDGET_LEVELS, "level (projected_over or over)"),
        ),
        # The line's own target and what its schedules still expect are
        # withheld, as budget_status withholds them per line; the actual is
        # the category's spending, an aggregate (decision 143, #979).
        amounts=("budget", "scheduled_remaining"),
        kept=("actual",),
    ),
    EventType(
        name="feed.auth_required",
        # Plaid ships switched off (#1030): SimpleFIN only here; restore the
        # Plaid actions (git history) when Plaid is released.
        description="A bank login needs the person; once per episode. provider says whose: "
        "simplefin (action simplefin_bridge: the person signs in again at SimpleFIN Bridge). "
        "An agent tells the person; it never repairs a link or asks for a bank password.",
        properties={
            "connection_id": UUID_S,
            "institution": STR_N,
            "code": STR_N,
            "provider": STR_N,
            "action": STR_N,
        },
        required=("connection_id", "institution", "code", "provider", "action"),
        project=_feed_auth_required,
    ),
    EventType(
        name="feed.stale",
        description="A synced account's bank balance date stopped moving for more than "
        "feed_stale_days days; once per account and frozen date.",
        properties={
            "connection_id": UUID_S,
            "account": PATH_N,
            "institution": STR_N,
            "balance_date": DATE_S,
            "stale_days": INT_S,
        },
        required=("connection_id", "account", "institution", "balance_date", "stale_days"),
        project=_feed_stale,
        filters=(account_filter(),),
    ),
    EventType(
        name="balance.drift",
        description="After a sync, a synced account's bank-reported balance disagrees with the "
        "ledger; once per drift episode. delta is measured on the basis mode names.",
        properties={
            "account_id": UUID_S,
            "account": PATH_S,
            "currency": STR_N,
            "reported": DEC_S,
            "ledger_posted": DEC_S,
            "ledger_pending": DEC_S,
            "delta": DEC_S,
            "mode": STR_S,
            "basis_pinned": {"type": "boolean"},
            "balance_date": DATE_N,
        },
        required=(
            "account_id",
            "account",
            "reported",
            "ledger_posted",
            "ledger_pending",
            "delta",
            "mode",
            "balance_date",
        ),
        project=_balance_drift,
        filters=(account_filter(), min_amount_filter("delta", "difference")),
        amounts=("delta",),
        kept=("reported", "ledger_posted", "ledger_pending"),
    ),
    EventType(
        name="feed.sign_changed",
        description="After an import, the bank re-sent transactions the ledger already holds "
        "with the opposite sign: it may have changed how it signs amounts on that account "
        "(#638). Once per original row, summed per account and sync; copies of posted rows "
        "were skipped (skipped), copies of open pendings imported (imported). Tell the person; "
        "suggestion_id names the sign_change item on Needs attention, which says what to do.",
        properties={
            "account_id": UUID_S,
            "account": PATH_S,
            "count": INT_S,
            "skipped": INT_S,
            "imported": INT_S,
            "first_date": DATE_S,
            "last_date": DATE_S,
            "suggestion_id": UUID_N,
        },
        required=("account_id", "account", "count", "skipped", "imported", "first_date"),
        project=_feed_sign_changed,
        filters=(account_filter(),),
    ),
    EventType(
        name="suggestion.created",
        description="A new card lands in the suggestions inbox (a detected bill, a match, a "
        "transfer pair, a rule proposal...); decide it with list_suggestions and "
        "decide_suggestion.",
        properties={
            "suggestion_id": UUID_S,
            "kind": STR_S,
            "source": STR_S,
            "account": PATH_N,
            "counterparty_account": PATH_N,
            "amount": DEC_N,
            "expected_date": DATE_N,
            "transaction_id": UUID_N,
            "template_id": UUID_N,
            "confidence": DEC_N,
        },
        required=("suggestion_id", "kind", "source"),
        project=_suggestion_created,
        filters=(
            enum_filter("kind", "kind", SUGGESTION_KINDS, "suggestion kind"),
            account_filter("account", "counterparty_account"),
        ),
        amounts=("amount",),
        kept=("confidence",),
    ),
    EventType(
        name="recurring.price_changed",
        description="A recurring charge's amount changed: an estimated schedule's estimate "
        "moved (match_id names the match), or a fixed schedule's amount was updated to a new "
        "price, by a person, an agent or an accepted offer after a changed charge (fixed "
        "true, match_id null).",
        properties={
            "schedule_id": UUID_S,
            "match_id": UUID_N,
            "account": PATH_N,
            "category": PATH_N,
            "old_estimate": DEC_S,
            "new_estimate": DEC_S,
            "delta": DEC_S,
            "fixed": {"type": "boolean"},
        },
        required=(
            "schedule_id",
            "match_id",
            "account",
            "category",
            "old_estimate",
            "new_estimate",
            "delta",
        ),
        project=_recurring_price_changed,
        filters=(account_filter(), category_filter(), min_amount_filter("delta", "change")),
        amounts=("old_estimate", "new_estimate", "delta"),
    ),
    EventType(
        name="variance.threshold",
        description="A confirmed match's posted amount differs from the expected amount by "
        "more than the variance threshold.",
        properties={
            "match_id": UUID_S,
            "expected_id": UUID_N,
            "posted_id": UUID_N,
            "account": PATH_N,
            "category": PATH_N,
            "expected_amount": DEC_S,
            "variance": DEC_S,
            "ratio": DEC_N,
        },
        required=(
            "match_id",
            "expected_id",
            "posted_id",
            "account",
            "category",
            "expected_amount",
            "variance",
            "ratio",
        ),
        project=_variance_threshold,
        filters=(account_filter(), category_filter(), min_amount_filter("variance", "variance")),
        amounts=("expected_amount", "variance"),
        kept=("ratio",),
    ),
    EventType(
        name="asset.stale",
        description="A hand-valued asset's value is older than its revalue_after_days (the "
        "daily check at 07:20 UTC); once per stale value.",
        properties={
            "account_id": UUID_S,
            "account": PATH_S,
            "last_valued": DATE_N,
            "revalue_after_days": INT_S,
        },
        required=("account_id", "account", "last_valued", "revalue_after_days"),
        project=_asset_stale,
        filters=(account_filter(),),
    ),
    EventType(
        name="transaction.posted",
        description="A transaction reached posted: a bank row cleared, an import, or one "
        "entered as posted.",
        properties={
            "transaction_id": UUID_N,
            "date": DATE_S,
            "account": PATH_N,
            "counterparty_account": PATH_N,
            "category": PATH_N,
            "amount": DEC_N,
            "currency": STR_N,
            "correction": {
                "type": "object",
                "properties": {
                    "part": {"enum": ["reversal", "replacement", "restatement"]},
                    "corrects": UUID_N,
                },
                "required": ["part", "corrects"],
                "additionalProperties": False,
            },
        },
        required=("transaction_id", "date", "account", "counterparty_account", "category"),
        project=_transaction_posted,
        filters=(
            account_filter("account", "counterparty_account"),
            category_filter(),
            min_amount_filter("amount", "amount"),
        ),
        amounts=("amount",),
    ),
    EventType(
        name="transaction.voided",
        description="A person or an agent voided a row so it no longer counts: a posted row is "
        "corrected to zero, a pending row voided. transaction_id is the row taken "
        "out; voided_id the zero row a posted void left.",
        properties={
            "transaction_id": UUID_N,
            "voided_id": UUID_N,
            "void_id": UUID_S,
            "prior_status": {"type": "string", "enum": ["pending", "posted"]},
            "date": DATE_S,
            "account": PATH_N,
            "category": PATH_N,
            "amount": DEC_N,
        },
        required=(
            "transaction_id",
            "voided_id",
            "void_id",
            "prior_status",
            "date",
            "account",
            "category",
        ),
        project=_transaction_voided,
        filters=(account_filter(), category_filter(), min_amount_filter("amount", "amount")),
        amounts=("amount",),
    ),
    EventType(
        name="transaction.restored",
        description="A voided row was restored and counts again. transaction_id is the row that "
        "counts now; original_id the row the void had taken out, if its ID is still known.",
        properties={
            "transaction_id": UUID_N,
            "original_id": UUID_N,
            "void_id": UUID_S,
            "prior_status": {"type": "string", "enum": ["pending", "posted"]},
            "date": DATE_S,
            "account": PATH_N,
            "category": PATH_N,
            "amount": DEC_N,
        },
        required=(
            "transaction_id",
            "original_id",
            "void_id",
            "prior_status",
            "date",
            "account",
            "category",
        ),
        project=_transaction_restored,
        filters=(account_filter(), category_filter(), min_amount_filter("amount", "amount")),
        amounts=("amount",),
    ),
)

BY_NAME: dict[str, EventType] = {t.name: t for t in CATALOG}


def get(name: str) -> EventType | None:
    return BY_NAME.get(name)


def disclose(event_type: EventType, data: dict[str, Any], withheld: set[str]) -> dict[str, Any]:
    """The payload with the subscription's withheld fields left out, by the
    same engine as the tools (``privacy.scrub``). Payloads carry no names, so
    no dictionary is needed; a dropped amount is named in ``withheld``."""
    scrubber = privacy.Scrubber(
        withheld=withheld, emits=event_type.emits, dictionary=privacy.Dictionary()
    )
    scrubbed: dict[str, Any] = privacy.scrub(data, scrubber)
    return scrubbed
