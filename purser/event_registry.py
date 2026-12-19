"""Every event type Purser emits, and what each of its payload keys is (#979).

In tests (``events.STRICT``) ``events.emit`` refuses a type that is not here
and a payload key not declared for its type; a running instance records the
event, logs it, and gives tokens without admin scope only what is declared
(``declared_only``). ``tests/test_event_registry.py`` reads
the source for every ``emit`` call and fails on an emitted type missing here
(or a type here that nothing emits), so the list is the code's, not a seed's.

Each key is one of:

- ``amounts``: a single amount — one row's, one bill's, one line's, or a sum
  that is one item's when there is one (DESIGN §9). Withheld with
  ``withhold=amount`` on ``GET /events``, whose declaration is built from
  this registry (``event_paths``).
- ``payees``: a payee name, replaced by a reference with ``withhold=payee``.
- ``text``: a person's or a bank's own words (a description, a name, a note,
  a bank's message), withheld with ``withhold=description``.
- ``kept``: identifiers, dates, paths, codes, counts and flags: never money,
  never private text, never a decimal.
- ``kept_decimals``: a decimal kept on purpose, with the reason written down:
  an aggregate (a balance, a total over rows), or a figure that is not money
  (shares, a score, a period label, a security symbol: fund numbers and
  numeric tickers are digits only, #1222).

Paths are the payload's own: ``lines[].amount`` is the ``amount`` of each item
of the list ``lines``, ``rows[]`` the items of a list of plain values, and
``changes.*`` any key of the object ``changes`` (counts by kind).

The MCP Events catalog (``event_catalog``) is a separate, closed projection
of some of these types for ``events/poll`` and agent webhooks, with its own
``amounts`` and ``kept``; its types must be registered here, and a key both
carry under one name must be classified alike.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

DECIMAL = re.compile(r"^-?\d+(\.\d+)?$")

# Reasons a decimal is kept, written once.
BALANCE = "a balance, an aggregate (DESIGN §9)"
SHARES = "a number of shares, not money"
NOT_MONEY = "not money"
SYMBOL = "a security symbol, not money; fund numbers and numeric tickers are digits only"


class UnregisteredEvent(ValueError):
    """An event type no declaration names: refused at emission in tests
    (``events.STRICT``); logged and recorded in a running instance."""


class UndeclaredPayload(ValueError):
    """A payload key its type does not declare, or a decimal under a key not
    declared an amount or a kept decimal (strict emission, in tests)."""


@dataclass(frozen=True)
class EventType:
    name: str
    amounts: tuple[str, ...] = ()
    payees: tuple[str, ...] = ()
    text: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    kept_decimals: Mapping[str, str] = field(default_factory=dict)

    def classes(self) -> dict[str, tuple[str, ...]]:
        return {
            "amounts": self.amounts,
            "payees": self.payees,
            "text": self.text,
            "kept": self.kept,
            "kept_decimals": tuple(self.kept_decimals),
        }

    def paths(self) -> set[str]:
        return {p for paths in self.classes().values() for p in paths}

    def problems(self, payload: Mapping[str, Any]) -> list[str]:
        """What ``payload`` carries that this declaration does not allow: an
        undeclared path, or a decimal string under a path declared neither an
        amount nor a kept decimal (private text may be anything)."""
        undeclared, misdeclared = self.check(payload)
        return [*undeclared, *misdeclared]

    def check(self, payload: Mapping[str, Any]) -> tuple[list[str], list[str]]:
        """``problems``, in two lists: the paths this declaration does not
        name (``declared_only`` leaves them out for tokens without admin
        scope), and the decimals under a path declared plainly kept (served as
        declared: the declaration is what is wrong)."""
        declared = self.paths()
        decimal_ok = {*self.amounts, *self.kept_decimals, *self.payees, *self.text}
        undeclared: list[str] = []
        misdeclared: list[str] = []
        for path, value in _leaves(payload, "") if payload else ():
            match = _match(path, declared)
            if match is None:
                empty = value is None or value == [] or value == {}
                if empty and any(d.startswith((f"{path}.", f"{path}[")) for d in declared):
                    continue  # an empty container or a null whose keys are declared
                undeclared.append(f"{self.name}: undeclared payload key {path!r}")
            elif isinstance(value, str) and DECIMAL.match(value) and match not in decimal_ok:
                misdeclared.append(
                    f"{self.name}: {path!r} holds a decimal but is declared kept; declare it an "
                    "amount, or a kept decimal with its reason"
                )
        return undeclared, misdeclared


def _leaves(value: Any, path: str) -> Iterator[tuple[str, Any]]:
    if isinstance(value, Mapping) and value:
        for key, inner in value.items():
            yield from _leaves(inner, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list) and value:
        for inner in value:
            yield from _leaves(inner, f"{path}[]")
    else:
        yield path, value


def _match(path: str, declared: set[str]) -> str | None:
    if path in declared:
        return path
    for pattern in declared:
        if (
            pattern.endswith(".*")
            and path.startswith(pattern[:-1])
            and "." not in path[len(pattern) - 1 :]
        ):
            return pattern
    return None


def _t(
    name: str,
    kept: str = "",
    *,
    amounts: str = "",
    payees: str = "",
    text: str = "",
    decimals: Mapping[str, str] | None = None,
) -> EventType:
    return EventType(
        name=name,
        amounts=tuple(amounts.split()),
        payees=tuple(payees.split()),
        text=tuple(text.split()),
        kept=tuple(kept.split()),
        kept_decimals=dict(decimals or {}),
    )


_TRANSFER_MERGE = (
    "outgoing_id incoming_id outgoing_status incoming_status pair_key remainder_category signal"
)
_SPLIT_BACKING = "seq transaction_id line"

TYPES: tuple[EventType, ...] = (
    _t("agent_request.queued", "request_id mode kinds[] follow_up"),
    _t("agent_request.answered", "request_id mode outcome reported_changes"),
    # -- accounts ---------------------------------------------------------------
    _t("account.closed", "path closed_at"),
    _t("account.reopened", "path"),
    _t("account.deleted", "path"),
    _t("account.moved", "path from_path accounts_moved"),
    _t("account.feed_rows_purged", "path transactions_deleted"),
    _t("loan.terms_set", "account account_id operation"),
    _t("loan.rate_changed", "account account_id operation effective_on"),
    _t(
        "account.retired_rows_purged",
        "path batches[] rows[] transactions_voided transactions_deleted transactions_restored",
        # The change in the account's balance is the sum of the rows purged
        # from it: with one row purged it is that row's amount (#979).
        amounts="balance_change",
    ),
    _t(
        "account.starting_balance_set",
        "path currency account_id reason date basis bank_balance_date raw_fetch_id transaction_id",
        amounts="amount previous_amount",
        decimals={"bank_balance": BALANCE},
    ),
    _t(
        "account.balance_adjusted",
        "path currency account_id as_of transaction_id raw_fetch_id split_entries "
        "split_cards suspect_sign[]",
        # held_for_split_entries is one entry's leg when one entry waits
        # (#977, #1042); held_for_split_cards / split_cards are its
        # deprecated aliases (decision 180's names), kept for one release.
        amounts="amount held_for_split_entries held_for_split_cards",
        decimals={
            "reported": BALANCE,
            "holdings_value": "the account's holdings, valued: an aggregate",
            "postings_before": BALANCE,
        },
    ),
    _t(
        "account.reconciled",
        "path currency reconciliation_id as_of basis component adjustment_tx_id",
        amounts="adjustment",
        text="note",
        decimals={
            "statement_balance": BALANCE,
            "target_balance": BALANCE,
            "ledger_balance": BALANCE,
        },
    ),
    # -- assets and loans ---------------------------------------------------------
    _t(
        "asset.value_changed",
        "path currency account_id as_of transaction_id kind reverses",
        amounts="amount",
        # A caller's retry key ("valuation-2026-12"), its own words.
        text="reference",
    ),
    _t("asset.stale", "account last_valued revalue_after_days"),
    # -- feeds ------------------------------------------------------------------
    _t(
        "balance.drift",
        "account mode balance_date raw_fetch_id currency basis_pinned",
        amounts="delta",
        decimals={"reported": BALANCE, "ledger_posted": BALANCE, "ledger_pending": BALANCE},
    ),
    _t("feed.auth_required", "conn_id institution code", text="message"),
    _t("feed.account_failed", "account institution code", text="message"),
    _t("feed.recovered", "kind conn_id institution account balance_date stale_since"),
    _t("feed.stale", "account institution balance_date stale_days"),
    _t(
        "feed.sign_changed",
        "account_id account count skipped imported first_date last_date feed_invert "
        "suggestion_id raw_fetch_id pairs[].account_id pairs[].date pairs[].original_id "
        "pairs[].bank_row_id pairs[].outcome pairs[].raw_fetch_id pairs[].voided",
        amounts="pairs[].was pairs[].now",
    ),
    _t(
        "pending.vanished",
        "date transfer_account_id transfer_destination retained_transfer_id",
        text="description",
    ),
    # A provider's error, which can quote the bank's own words; access_refused
    # is Purser's own words when the service refused Purser's access (#1098).
    _t("sync.failed", "provider deferred access_refused", text="error"),
    # -- holdings and prices ------------------------------------------------------
    _t(
        "holdings.captured",
        "account kind as_of completeness changes.* repeat",
        decimals={"symbols[]": SYMBOL, "skipped_symbols[]": SYMBOL},
    ),
    _t(
        "award.updated",
        "award_id change vest_date account linked",
        decimals={"net_quantity": SHARES, "symbol": SYMBOL},
    ),
    _t(
        "position.updated",
        "account position_id change lot_id events first last kind occurred_on "
        "cash_transaction_id linked_lot_id",
        text="name",
        decimals={"quantity_held": SHARES, "symbol": SYMBOL},
    ),
    _t("price.fetch_failed", "provider status reason", decimals={"symbol": SYMBOL}),
    _t("price.stale", "price_as_of stale_days", decimals={"symbol": SYMBOL}),
    _t("holding.period_open", "account since stale_days"),
    _t(
        "holding.unpriced",
        "account as_of unpriceable",
        # Shares with no price beside them: the position's size, not money
        # (#979; the positions routes keep shares and withhold prices too).
        decimals={"quantity": SHARES, "symbol": SYMBOL},
    ),
    # -- the ledger -------------------------------------------------------------
    _t("transaction.posted", "date", text="description"),
    _t("transaction.voided", "voided_id void_id reason duplicate_of prior_status date"),
    _t("transaction.void_posted", "original_id void_id reason date"),
    _t("transaction.restored", "original_id void_id prior_status date"),
    _t(
        "transaction.split",
        "seq transaction_id replaces_id account lines[].target lines[].backing[].id "
        "lines[].backing[].status restored_ids[]",
        amounts="amount lines[].amount",
    ),
    _t("transaction.unsplit", "transaction_id replaces_id account category restored_ids[]"),
    _t(
        "transaction.split_backing_added",
        f"{_SPLIT_BACKING} to_id to_status date automatic suggestion_id",
        amounts="line_amount amount",
    ),
    _t(
        "transaction.split_backing_removed",
        f"{_SPLIT_BACKING} from_id restored_id status reason",
        amounts="line_amount",
    ),
    # -- merges: bank rows settle split entries (#1042, decision 185) -----------
    # The transaction.split_backing_* types above are decision 180's names,
    # emitted beside these for a one-to-one settlement for one release
    # (A11's deprecation plan), then retired.
    _t(
        "merge.created",
        "merge_id account_id account kind automatic converted date split_ids[] row_ids[]",
        amounts="amount",
    ),
    _t(
        "merge.removed",
        "merge_id account_id account kind reason split_ids[] row_ids[]",
        amounts="amount",
    ),
    # -- transfers --------------------------------------------------------------
    _t("transfer.confirmed", _TRANSFER_MERGE, amounts="remainder"),
    _t("transfer.auto_linked", _TRANSFER_MERGE, amounts="remainder"),
    _t("transfer.candidate", "pair_key outgoing_id incoming_id", amounts="amount"),
    _t("transfer.converted", "transfer_id account counterparty_account automated"),
    _t("transfer.bank_posted", "account_id raw_fetch_id date"),
    _t("transfer.absorbed", "transfer_id absorbed_id absorbed_status content_hash signal"),
    _t(
        "transfer.unlinked",
        "transfer_id transfer_voided resurrected[].id resurrected[].content_hash pair_key",
    ),
    # -- matching, schedules, forecasts -------------------------------------------
    _t(
        "match.proposed",
        "expected_id posted_id",
        amounts="variance",
        decimals={"score": "a match score, not money"},
    ),
    _t(
        "match.confirmed",
        "auto rule",
        amounts="variance",
        decimals={"score": "a match score, not money"},
    ),
    _t(
        "variance.threshold",
        amounts="expected_amount variance",
        decimals={"ratio": "a variance's ratio, not money"},
    ),
    _t(
        "recurring.price_changed",
        "schedule_id match_id fixed",
        amounts="old_estimate new_estimate delta",
        # The payee, or the schedule's name when it has none.
        payees="payee",
    ),
    _t("bill.late", "date aging_days", amounts="amount", payees="payee"),
    _t(
        "forecast.shortfall",
        "key account date threshold_kind",
        amounts="min_balance",
        decimals={"low": "a projected balance"},
    ),
    _t(
        "budget.threshold",
        "budget_id category level",
        # The line's own target and what its schedules still expect are its
        # own figures, withheld as budget_status withholds them per line; the
        # actual is the category's spending, an aggregate (decision 143, #979).
        amounts="budget scheduled_remaining",
        decimals={
            "actual": "the category's spending in the period: an aggregate (decision 143)",
            "period": "a period label (a yearly line's is a year, 2026), not money",
        },
    ),
    # -- suggestions ------------------------------------------------------------
    _t(
        "suggestion.created",
        "kind source transaction_id account row_ids[] template_id counterparty_account "
        "schedule_id count expected_date",
        amounts="posted_amount amount",
        payees="payee",
        text="name label",
        decimals={"confidence": "a detector's score, not money"},
    ),
    _t("suggestion.decided", "kind decision status result_entity_type result_entity_id"),
)

REGISTRY: dict[str, EventType] = {t.name: t for t in TYPES}
assert len(REGISTRY) == len(TYPES), "an event type is declared twice"


_DROP = object()


def declared_only(name: str, payload: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """``payload`` with only what ``name``'s declaration names, and the paths
    left out: what ``GET /events`` gives a token without admin scope, so a key
    a running instance emitted outside its declaration (strict emission
    refuses one in tests) never reaches it. An unregistered type keeps
    nothing: its paths are all left out. Declared keys then follow the
    request's ``withhold`` as usual."""
    event_type = REGISTRY.get(name)
    declared_paths = event_type.paths() if event_type is not None else set()
    dropped: list[str] = []

    def keep(value: Any, path: str) -> Any:
        if path and _match(path, declared_paths) is not None:
            return value
        if isinstance(value, Mapping) and value:
            out = {}
            for key, inner in value.items():
                kept = keep(inner, f"{path}.{key}" if path else str(key))
                if kept is not _DROP:
                    out[key] = kept
            return out if out or not path else _DROP
        if isinstance(value, list) and value:
            items = [kept for inner in value if (kept := keep(inner, f"{path}[]")) is not _DROP]
            return items if items else _DROP
        prefix = (f"{path}.", f"{path}[")
        empty = value is None or value == [] or value == {}
        if empty and any(d.startswith(prefix) for d in declared_paths):
            return value
        dropped.append(path)
        return _DROP

    kept = keep(dict(payload), "")
    return (kept if isinstance(kept, dict) else {}), sorted(set(dropped))


def declared(name: str) -> EventType:
    found = REGISTRY.get(name)
    if found is None:
        raise UnregisteredEvent(
            f"event type {name!r} is not declared in purser/event_registry.py: declare it, "
            "with every payload key classified, before emitting it"
        )
    return found


def event_paths(kind: str) -> tuple[str, ...]:
    """``GET /events``' declaration paths for ``kind`` (``amounts`` or
    ``text``) across every type: ``[].payload.<path>``."""
    paths = {p for t in TYPES for p in getattr(t, kind)}
    return tuple(f"[].payload.{p}" for p in sorted(paths))
