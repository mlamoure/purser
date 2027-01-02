"""whats_new: the agent-briefing digest over the events stream (issue #77).

One call compacts everything since the caller's cursor into pre-summarized
sections — counts and totals for everything, itemized lines only for what
clears the materiality bar (plus every variance breach, shortfall, and
price change). Pages the same durable events table as webhook replay, with
the same (at, id) keyset cursor, so consecutive cursor-chained calls never
repeat nor drop an event.

The primary rendering is the agent's own narration; the digest widget is a
compact receipt.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from purser import charts, clock, due_entries, merges, webhooks
from purser.models import Event, Match, Payee, Posting, Schedule, Transaction

DEFAULT_MATERIALITY = Decimal("50")
SCAN_LIMIT = 500  # events examined per call; events_truncated resumes exactly
DEFAULT_WINDOW_DAYS = 7  # first call (no cursor) looks back this far

NOTABLE_CAP = 3
MATCHES_CAP = 3
PRICE_CHANGES_CAP = 3
FORECAST_FLAGS_CAP = 2
BALANCE_DRIFTS_CAP = 3
UPCOMING_CAP = 4
PENDINGS_VANISHED_CAP = 3
STALE_PRICES_CAP = 3
UNPRICED_HOLDINGS_CAP = 3
OPEN_PERIODS_CAP = 3
STALE_ASSETS_CAP = 10
BUDGET_CAP = 3
SPLITS_BACKED_CAP = 3
FEED_PROBLEMS_CAP = 5  # per list: logins needing the user, failing, stale
SIGN_CHANGES_CAP = 3
VOID_POSTED_CAP = 3
SUSPECT_TRUE_UPS_CAP = 3


def _sign_change_lines(event_rows: list[Event]) -> list[dict[str, Any]]:
    """``feed.sign_changed`` (#638): one line per account and sync, the rows
    the bank re-sent with the opposite sign that nobody was told of before."""
    return [
        {
            "account": e.payload.get("account") or str(e.entity_id),
            "rows": int(e.payload.get("count") or 0),
            "skipped": int(e.payload.get("skipped") or 0),
            "first_date": e.payload.get("first_date"),
            "suggestion_id": e.payload.get("suggestion_id"),
        }
        for e in event_rows
    ]


def _void_posted_lines(event_rows: list[Event]) -> list[dict[str, Any]]:
    """``transaction.void_posted`` (#637, decision 174): a charge a person
    voided while it was pending has posted, and the posted row counts. One
    line per posted row; void it if it should not count."""
    return [
        {
            "transaction_id": str(e.entity_id),
            "voided_pending_id": e.payload.get("original_id"),
            "date": e.payload.get("date"),
        }
        for e in event_rows
    ]


def _suspect_true_up_lines(event_rows: list[Event]) -> list[dict[str, Any]]:
    """``account.balance_adjusted`` events whose adjustment is exactly what
    rows imported with the wrong sign produce (``suspect_sign``, #638): the
    adjustment posted; the rows it names may be backwards."""
    return [
        {
            "account": e.payload.get("path") or str(e.entity_id),
            "amount": e.payload.get("amount"),
            "as_of": e.payload.get("as_of"),
            "transaction_ids": list(e.payload.get("suspect_sign") or []),
        }
        for e in event_rows
        if e.payload.get("suspect_sign")
    ]


def _drift_line(event: Event) -> dict[str, Any]:
    """One ``balance_drifts`` entry. ``basis`` is the ledger basis the delta is
    measured on (the event's ``mode``: posted_only when the bank's balance
    leaves pendings out, decision 64), present only when the event recorded
    one; ``pinned: true`` only when that basis is the account's pin rather
    than learned (the event's ``basis_pinned``, decision 83) — guardrail 6."""
    line: dict[str, Any] = {
        "account": event.payload.get("account") or str(event.entity_id),
        "delta": event.payload.get("delta", "0"),
        "balance_date": event.payload.get("balance_date"),
    }
    basis = event.payload.get("mode")
    if isinstance(basis, str) and basis:
        line["basis"] = basis
        if event.payload.get("basis_pinned") is True:
            line["pinned"] = True
    return line


def _real_leg(tx: Transaction) -> Posting | None:
    real = [p for p in tx.postings if not p.account.is_virtual]
    return real[0] if len(real) == 1 else None


def _tx_lines(session: Session, event_rows: list[Event], materiality: Decimal) -> dict[str, Any]:
    ids = [e.entity_id for e in event_rows if e.entity_id is not None]
    txs = (
        {
            t.id: t
            for t in session.execute(select(Transaction).where(Transaction.id.in_(ids))).scalars()
        }
        if ids
        else {}
    )
    count = 0
    total = Decimal(0)
    notable: list[dict[str, Any]] = []
    # A row a void took out of the books, or its zero head (decision 174).
    from purser import voids

    voided = voids.voided_ids(session, txs.keys())
    for event in event_rows:
        tx = txs.get(event.entity_id) if event.entity_id else None
        if tx is None:
            count += 1
            continue
        count += 1
        leg = _real_leg(tx)
        amount = Decimal(leg.amount) if leg is not None else Decimal(0)
        total += abs(amount)
        # voided/superseded rows still count, but they aren't notable lines
        if tx.status == "void" or tx.superseded_by is not None or tx.id in voided:
            continue
        if abs(amount) > materiality:
            notable.append(
                {
                    "payee": tx.payee.label if tx.payee else None,
                    # A payee-less row is labelled by its description, in its
                    # own key so a call that withholds descriptions can drop it (#437).
                    **({"description": tx.description} if not tx.payee else {}),
                    "amount": str(amount),
                    "transaction_id": str(tx.id),
                }
            )
    return {
        "count": count,
        "total": str(total.quantize(Decimal("0.01"))),
        "notable": notable[:NOTABLE_CAP],
        "truncated": len(notable) > NOTABLE_CAP,
    }


def _vanished_lines(
    session: Session, event_rows: list[Event], materiality: Decimal
) -> dict[str, Any]:
    """Pending rows the feed voided with no posted successor (``pending.vanished``,
    #282): the bank dropped them. A dropped hold is routine; a dropped refund or
    a charge that later posts under another amount is worth a look, so every one
    is counted and those above the materiality bar are itemized, largest first.
    A pending whose posted row came in a later fetch is left out (#1595); a
    transfer to review stays, since the posted row does not rebuild it.
    """
    ids = [e.entity_id for e in event_rows if e.entity_id is not None]
    txs = (
        {
            t.id: t
            for t in session.execute(
                select(Transaction)
                .where(Transaction.id.in_(ids))
                .options(
                    selectinload(Transaction.postings).selectinload(Posting.account),
                    selectinload(Transaction.payee),
                )
            ).scalars()
        }
        if ids
        else {}
    )
    event_rows = [
        event
        for event in event_rows
        if (event.payload or {}).get("transfer_account_id")
        or (tx := txs.get(event.entity_id) if event.entity_id else None) is None
        or tx.superseded_by is None
    ]
    notable: list[tuple[Decimal, dict[str, Any]]] = []
    for event in event_rows:
        tx = txs.get(event.entity_id) if event.entity_id else None
        if tx is None:
            continue
        own = (event.payload or {}).get("transfer_account_id")
        leg = (
            next((p for p in tx.postings if str(p.account_id) == own), None)
            if own
            else _real_leg(tx)
        )
        if leg is None:
            continue
        amount = Decimal(leg.amount)
        if own or abs(amount) > materiality:
            notable.append(
                (
                    abs(amount),
                    {
                        "payee": tx.payee.label if tx.payee else None,
                        # A payee-less row is labelled by its description, in its
                        # own key so a call that withholds descriptions can drop it (#437).
                        **({"description": tx.description} if not tx.payee else {}),
                        "amount": str(amount),
                        "transaction_id": str(tx.id),
                        **(
                            {
                                "review_transfer_to": event.payload["transfer_destination"],
                                "account": str(leg.account.path),
                            }
                            if own
                            else {}
                        ),
                        **(
                            {"retained_transfer_id": event.payload["retained_transfer_id"]}
                            if event.payload.get("retained_transfer_id")
                            else {}
                        ),
                    },
                )
            )
    notable.sort(key=lambda entry: ("review_transfer_to" in entry[1], entry[0]), reverse=True)
    return {
        "count": len(event_rows),
        "notable": [line for _, line in notable[:PENDINGS_VANISHED_CAP]],
        "truncated": len(notable) > PENDINGS_VANISHED_CAP,
    }


def _overage(payload: dict[str, Any]) -> Decimal:
    """How far a ``budget.threshold`` line is over: the actual less the budget
    when it is over, the actual plus what is still scheduled less the budget
    when it is projected over."""
    try:
        budget = Decimal(str(payload.get("budget", "0")))
        actual = Decimal(str(payload.get("actual", "0")))
        scheduled = Decimal(str(payload.get("scheduled_remaining") or "0"))
    except ArithmeticError:
        return Decimal(0)
    if payload.get("level") == "projected_over":
        actual += scheduled
    return actual - budget


def _splits_backed(event_rows: list[Event]) -> dict[str, Any]:
    """Bank rows the import matched on its own to the split entry they
    settle (``merge.created`` with ``automatic``: one row for one entry,
    ``split_backing.settle``): counted, the largest itemized with the split's
    id, so an agent can say what it did and unmerge one if it is wrong."""
    lines = sorted(
        (
            {
                "transaction_id": e.payload["split_ids"][0],
                "row_id": e.payload["row_ids"][0],
                "account": e.payload["account"],
                "amount": e.payload["amount"],
                "date": e.payload["date"],
            }
            for e in event_rows
            if e.payload.get("automatic")
        ),
        key=lambda line: (-abs(Decimal(line["amount"])), line["row_id"]),
    )
    return {
        "count": len(lines),
        "lines": lines[:SPLITS_BACKED_CAP],
        "truncated": len(lines) > SPLITS_BACKED_CAP,
    }


def _splits_unattached(event_rows: list[Event]) -> dict[str, Any]:
    """Automatic matches the import took back because the transfer planner
    would now pair the row (``merge.removed`` with reason
    ``transfer_counterpart``; #627 review): the row is back as it was and its
    card waits in the inbox. Counted by row, the first few itemized."""
    lines = [
        {
            "transaction_id": e.payload["split_ids"][0],
            "row_id": row_id,
            "account": e.payload["account"],
        }
        for e in event_rows
        if e.payload.get("reason") == merges.REASON_TRANSFER_COUNTERPART and e.payload["split_ids"]
        for row_id in e.payload["row_ids"]
    ]
    return {
        "count": len(lines),
        "lines": lines[:SPLITS_BACKED_CAP],
        "truncated": len(lines) > SPLITS_BACKED_CAP,
    }


def _budget_lines(session: Session, event_rows: list[Event]) -> dict[str, Any]:
    """The active budget's expense lines that went over or are projected to
    (``budget.threshold``, #706): one line per category and period (``over``
    wins over ``projected_over`` when both fired in the window), counted, the
    largest overages itemized first, capped, each with a name unlike the
    others' (``charts.category_names``)."""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for event in event_rows:
        payload = event.payload
        key = (str(payload.get("category", "?")), str(payload.get("period", "")))
        seen = latest.get(key)
        if seen is not None and seen.get("level") == "over":
            continue
        latest[key] = payload
    lines = sorted(
        (
            {
                "category": payload.get("category", "?"),
                "period": payload.get("period"),
                "level": payload.get("level"),
                "budget": payload.get("budget"),
                "actual": payload.get("actual"),
                "scheduled_remaining": payload.get("scheduled_remaining"),
                "overage": str(_overage(payload).quantize(Decimal("0.01"))),
                "budget_id": payload.get("budget_id"),
            }
            for payload in latest.values()
        ),
        key=lambda line: (-Decimal(line["overage"]), str(line["category"]), str(line["period"])),
    )
    shown = lines[:BUDGET_CAP]
    names = charts.category_names(session, [str(line["category"]) for line in shown])
    return {
        "count": len(lines),
        "lines": [{**line, "name": names[str(line["category"])]} for line in shown],
        "truncated": len(lines) > BUDGET_CAP,
    }


def _match_lines(
    session: Session, confirmed: list[Event], breached_match_ids: set[uuid.UUID]
) -> tuple[list[dict[str, Any]], bool]:
    ids = [e.entity_id for e in confirmed if e.entity_id is not None]
    matches = (
        {m.id: m for m in session.execute(select(Match).where(Match.id.in_(ids))).scalars()}
        if ids
        else {}
    )
    posted_ids = [m.posted_id for m in matches.values() if m.posted_id is not None]
    posted_txns: dict[uuid.UUID, Transaction] = (
        {
            t.id: t
            for t in session.execute(
                select(Transaction)
                .where(Transaction.id.in_(posted_ids))
                .options(
                    selectinload(Transaction.postings).selectinload(Posting.account),
                    selectinload(Transaction.payee),
                )
            ).scalars()
        }
        if posted_ids
        else {}
    )
    lines: list[dict[str, Any]] = []
    for event in confirmed:
        match = matches.get(event.entity_id) if event.entity_id else None
        if match is None:
            continue
        posted = posted_txns.get(match.posted_id)
        name = None
        amount = Decimal(0)
        if posted is not None:
            leg = _real_leg(posted)
            amount = Decimal(leg.amount) if leg is not None else Decimal(0)
            name = posted.payee.name if posted.payee else posted.description
        lines.append(
            {
                "name": name or "matched bill",
                "amount": str(amount),
                "variance": str(Decimal(match.variance or 0)),
                "match_id": str(match.id),
                "_breach": match.id in breached_match_ids,
            }
        )
    # variance breaches are always itemized: they sort ahead of the cap
    lines.sort(key=lambda entry: not entry["_breach"])
    truncated = len(lines) > MATCHES_CAP
    lines = lines[:MATCHES_CAP]
    for entry in lines:
        entry.pop("_breach")
    return lines, truncated


def _bill_leg(tx: Transaction, schedules: dict[uuid.UUID, Schedule]) -> Posting | None:
    """The leg an upcoming row is a bill from (#357). A flat row has one real
    leg. A transfer schedule's instance (card or loan payment, contribution)
    has two, and the bill is the leg on the schedule's own account — the
    paying side, the perspective leg the matcher and the forecast use; a
    transfer INTO that account is an inflow there, so never a bill. Any other
    two-leg expected row names no paying side and is not listed."""
    schedule = schedules.get(tx.schedule_id) if tx.schedule_id is not None else None
    if schedule is not None and schedule.counterparty_account_id is not None:
        return next((p for p in tx.postings if p.account_id == schedule.account_id), None)
    return _real_leg(tx)


def _upcoming(session: Session, today: Any) -> dict[str, Any]:
    """The week's bills: expected outflows due in the next seven days, read
    from the paying leg (``_bill_leg``). An instance an open proposal already
    settles against a live bank row is paid, pending confirmation (decision
    76) — the same rule the forecast applies — so it is not listed as still
    to come."""
    from purser import matching

    rows = list(
        session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(
                due_entries.open_clause(),
                Transaction.entry_terms.is_(None),
                Transaction.date >= today,
                Transaction.date <= today + timedelta(days=7),
            )
            .order_by(Transaction.date)
        ).scalars()
    )
    schedule_ids = {tx.schedule_id for tx in rows if tx.schedule_id is not None}
    schedules = (
        {
            s.id: s
            for s in session.execute(
                select(Schedule).where(Schedule.id.in_(schedule_ids))
            ).scalars()
        }
        if schedule_ids
        else {}
    )
    total = Decimal(0)
    items: list[dict[str, Any]] = []
    legs = {tx.id: _bill_leg(tx, schedules) for tx in rows}
    due_on: dict[uuid.UUID, list[uuid.UUID]] = {}
    for tx_id, bill in legs.items():
        if bill is not None:
            due_on.setdefault(bill.account_id, []).append(tx_id)
    settled = {
        tx_id
        for account_id, ids in due_on.items()
        for tx_id in matching.proposed_settlements(session, account_id=account_id, expected_ids=ids)
    }
    for tx in rows:
        if tx.id in settled:
            continue
        leg = legs[tx.id]
        amount = Decimal(leg.amount) if leg is not None else Decimal(0)
        if amount >= 0:
            continue  # the week's bills, not expected income
        total += -amount
        items.append(
            {
                "date": tx.date.isoformat(),
                "name": tx.payee.name if tx.payee else (tx.description or "expected"),
                "amount": str(amount),
                "transaction_id": str(tx.id),
            }
        )
    return {
        "count": len(items),
        "total": str(total.quantize(Decimal("0.01"))),
        "items": items[:UPCOMING_CAP],
        "truncated": len(items) > UPCOMING_CAP,
    }


SUGGESTIONS_CAP = 3


def _suggestions_block(session: Session) -> dict[str, Any]:
    """Open inbox count plus the top few by confidence (#233): "what needs my
    attention" in one section, never the whole inbox."""
    from purser import suggestions

    rows = suggestions.list_suggestions(session, limit=SUGGESTIONS_CAP)
    names = suggestions.AccountNames(session)
    return {
        "open": sum(suggestions.open_counts(session).values()),
        "top": [
            {
                "id": str(r.id),
                "headline": suggestions.headline(r, names),
                "confidence": str(r.confidence) if r.confidence is not None else None,
                "source": r.source,
            }
            for r in rows
        ],
    }


def _review_block(session: Session) -> dict[str, Any]:
    """How many transactions need review, by reason (decision 141): read
    live, so the brief keeps counting a row until it is fixed."""
    from purser import review

    counts = review.counts(session)
    return {
        "needs_review": counts["total"],
        "uncategorized": counts[review.REASON_UNCATEGORIZED],
        "reconciliation_adjustments": counts[review.REASON_ADJUSTMENT],
    }


def _feed_block(session: Session) -> dict[str, Any]:
    """Feed problems open now (#480), from each connection's latest sync —
    not the event window, so the brief keeps naming a bank until it is
    fixed. Each list is capped; ``truncated`` says one was cut."""
    from purser.feed import health

    problems = health.open_problems(session)
    return {
        **{key: rows[:FEED_PROBLEMS_CAP] for key, rows in problems.items()},
        "truncated": any(len(rows) > FEED_PROBLEMS_CAP for rows in problems.values()),
    }


def _stale_assets_block(session: Session) -> list[dict[str, Any]]:
    """Hand-valued assets whose value is older than their limit (#568), read
    live (not the event window), so the brief names an asset until its value
    is refreshed. Capped."""
    from purser import assets

    return [
        {
            "account": s.account.path,
            "last_valued": s.last_valued.isoformat() if s.last_valued else None,
            "revalue_after_days": s.revalue_after_days,
        }
        for s in assets.stale_assets(session)[:STALE_ASSETS_CAP]
    ]


def whats_new(
    session: Session,
    *,
    since_cursor: str | None = None,
    materiality: Decimal = DEFAULT_MATERIALITY,
    scan_limit: int = SCAN_LIMIT,
) -> dict[str, Any]:
    """Everything material since the cursor, pre-summarized per section.

    Cursor semantics: pass the returned ``cursor`` next time to get only new
    events (keyset over (at, id) — same recipe as webhook replay, issue #52).
    A full ``scan_limit`` page sets ``events_truncated``; calling again with
    the returned cursor resumes exactly where this call stopped.
    """
    since_id = uuid.UUID(since_cursor) if since_cursor else None
    now = datetime.now(UTC)
    events = webhooks.replay_events(
        session,
        since_id=since_id,
        since=None if since_id else now - timedelta(days=DEFAULT_WINDOW_DAYS),
        limit=scan_limit,
    )
    by_type: dict[str, list[Event]] = {}
    for event in events:
        by_type.setdefault(event.type, []).append(event)

    breached_match_ids = {
        e.entity_id for e in by_type.get("variance.threshold", []) if e.entity_id is not None
    }
    matches, matches_truncated = _match_lines(
        session, by_type.get("match.confirmed", []), breached_match_ids
    )

    # The schedule's payee as it is named now, not as the event recorded it,
    # so the minimal-disclosure scrub (#437) recognizes it after a rename.
    def _schedule_uuid(raw: Any) -> uuid.UUID | None:
        try:
            return uuid.UUID(str(raw)) if raw else None
        except ValueError:
            return None

    schedule_ids = {
        sid
        for e in by_type.get("recurring.price_changed", [])
        if (sid := _schedule_uuid(e.payload.get("schedule_id"))) is not None
    }
    current_payee: dict[uuid.UUID, str] = (
        {
            schedule_id: name
            for schedule_id, name in session.execute(
                select(Schedule.id, Payee.name)
                .join(Payee, Payee.id == Schedule.payee_id)
                .where(Schedule.id.in_(schedule_ids))
            )
        }
        if schedule_ids
        else {}
    )
    price_changes = [
        {
            "payee": current_payee.get(
                _schedule_uuid(e.payload.get("schedule_id")) or uuid.UUID(int=0),
                e.payload.get("payee", "?"),
            ),
            "delta": e.payload.get("delta", "0"),
            "schedule_id": e.payload.get("schedule_id", ""),
        }
        for e in by_type.get("recurring.price_changed", [])
    ]
    forecast_flags = [
        {
            "account": e.payload.get("account") or str(e.entity_id),
            "low": e.payload.get("low"),
            "date": e.payload.get("date", ""),
            **({"threshold_kind": kind} if (kind := e.payload.get("threshold_kind")) else {}),
        }
        for e in by_type.get("forecast.shortfall", [])
    ]
    balance_drifts = [_drift_line(e) for e in by_type.get("balance.drift", [])]
    # A manual position's symbol turned stale or has no price (#390): one line
    # per transition, newest last, like the stream they come from.
    stale_prices = [
        {
            "symbol": e.payload.get("symbol", "?"),
            "price_as_of": e.payload.get("price_as_of"),
        }
        for e in by_type.get("price.stale", [])
    ]
    # A feed position with no value that no stored close prices (#392): one
    # line per account and symbol when it turns unpriced; unpriceable when
    # its symbol is no ticker (no recorded close can value it).
    unpriced_holdings = [
        {
            "account": e.payload.get("account", "?"),
            "symbol": e.payload.get("symbol", "?"),
            "quantity": e.payload.get("quantity"),
            "as_of": e.payload.get("as_of"),
            **({"unpriceable": True} if e.payload.get("unpriceable") else {}),
        }
        for e in by_type.get("holding.unpriced", [])
    ]

    # A feed account still showing its hand-tracked set because no fetch has
    # ended its manual period (#422): one line per account and switch.
    open_periods = [
        {
            "account": e.payload.get("account", "?"),
            "since": e.payload.get("since"),
        }
        for e in by_type.get("holding.period_open", [])
    ]

    sign_changes = _sign_change_lines(by_type.get("feed.sign_changed", []))
    voided_posted = _void_posted_lines(by_type.get("transaction.void_posted", []))
    suspect_true_ups = _suspect_true_up_lines(by_type.get("account.balance_adjusted", []))

    return {
        "cursor": str(events[-1].id) if events else since_cursor,
        "transactions": _tx_lines(session, by_type.get("transaction.posted", []), materiality),
        "matches": matches,
        "matches_truncated": matches_truncated,
        "price_changes": price_changes[:PRICE_CHANGES_CAP],
        "price_changes_truncated": len(price_changes) > PRICE_CHANGES_CAP,
        "forecast_flags": forecast_flags[:FORECAST_FLAGS_CAP],
        "balance_drifts": balance_drifts[:BALANCE_DRIFTS_CAP],
        "balance_drifts_truncated": len(balance_drifts) > BALANCE_DRIFTS_CAP,
        "pendings_vanished": _vanished_lines(
            session, by_type.get("pending.vanished", []), materiality
        ),
        "stale_prices": stale_prices[:STALE_PRICES_CAP],
        "stale_prices_truncated": len(stale_prices) > STALE_PRICES_CAP,
        "unpriced_holdings": unpriced_holdings[:UNPRICED_HOLDINGS_CAP],
        "unpriced_holdings_truncated": len(unpriced_holdings) > UNPRICED_HOLDINGS_CAP,
        "open_manual_periods": open_periods[:OPEN_PERIODS_CAP],
        "open_manual_periods_truncated": len(open_periods) > OPEN_PERIODS_CAP,
        "sign_changes": sign_changes[:SIGN_CHANGES_CAP],
        "sign_changes_truncated": len(sign_changes) > SIGN_CHANGES_CAP,
        "voided_pendings_posted": voided_posted[:VOID_POSTED_CAP],
        "voided_pendings_posted_truncated": len(voided_posted) > VOID_POSTED_CAP,
        "suspect_true_ups": suspect_true_ups[:SUSPECT_TRUE_UPS_CAP],
        "suspect_true_ups_truncated": len(suspect_true_ups) > SUSPECT_TRUE_UPS_CAP,
        "upcoming": _upcoming(session, clock.ledger_today()),
        "review": _review_block(session),
        "suggestions": _suggestions_block(session),
        "sync": {"failures": len(by_type.get("sync.failed", []))},
        "feed": _feed_block(session),
        "stale_assets": _stale_assets_block(session),
        "budget": _budget_lines(session, by_type.get("budget.threshold", [])),
        "splits_backed": _splits_backed(by_type.get(merges.EVENT_CREATED, [])),
        "splits_unattached": _splits_unattached(by_type.get(merges.EVENT_REMOVED, [])),
        "events_truncated": len(events) == scan_limit,
    }
