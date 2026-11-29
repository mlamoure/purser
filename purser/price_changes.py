"""Price changes on fixed-amount schedules (issue #715, DESIGN decision 146).

A fixed schedule's bank row may post at a new amount. The matcher settles it
either way (posted amount wins, decision 69). What a schedule's
``on_price_change`` adds:

- ``alert``: once the latest charges are at a new price
  (``core.price_changes.new_price``), a ``kind='price_change'`` suggestion asks
  whether to update the schedule's amount, and ``recurring.price_changed`` is
  emitted. Accepting it sets the amount; dismissing it is remembered for that
  price. The card is withdrawn when the condition no longer holds.
- ``ask``: the matcher proposes a differing bank row instead of confirming it
  (``matching._match_expected``); this module only reads the thresholds.
- ``ignore``: nothing.

Charges are what ``schedules.matched_actuals`` counts — each confirmed match
followed to its posted chain head, seen from the schedule's account — plus
whether a person already knew that occurrence's amount (an override pinned
it, or a statement was recorded for it).
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import appsettings, events
from purser import suggestions as suggestions_service
from purser.core import price_changes as core
from purser.models import (
    Account,
    InstanceStatement,
    Match,
    Posting,
    Schedule,
    Suggestion,
    Transaction,
)

MODES = ("alert", "ask", "ignore")
DETECTOR = "price_change"
# Charges read per schedule: enough for the largest confirm_after (6) plus the
# older one that must exist before it.
HISTORY = 8


def threshold() -> core.Threshold:
    settings = appsettings.effective()
    return core.Threshold(
        min_amount=Decimal(str(settings.price_change_min_amount)),
        min_percent=Decimal(str(settings.price_change_min_percent)),
    )


def confirm_after() -> int:
    return int(appsettings.effective().price_change_confirm_after)


def default_mode() -> str:
    mode = str(appsettings.effective().price_change_default)
    return mode if mode in MODES else "alert"


def fixed_amount(schedule: Schedule) -> Decimal | None:
    """The schedule's declared amount when it has one a price can change:
    a fixed amount that no statement cycle sizes."""
    if (
        schedule.amount_type != "fixed"
        or schedule.payment_amount is not None
        or schedule.amount is None
    ):
        return None
    return Decimal(schedule.amount)


def posted_amount(schedule: Schedule, tx: Transaction) -> Decimal | None:
    """One bank row's amount from the schedule's account: its leg there, or
    for a transfer settled from the far side the negated counterparty leg
    (as ``schedules.matched_actuals`` reads it)."""
    real = [p for p in tx.postings if not p.account.is_virtual]
    own = next((p for p in real if p.account_id == schedule.account_id), None)
    if own is not None:
        return Decimal(own.amount)
    far = next((p for p in real if p.account_id == schedule.counterparty_account_id), None)
    if far is not None:
        return -Decimal(far.amount)
    return Decimal(real[0].amount) if len(real) == 1 else None


def charges(session: Session, schedule: Schedule) -> list[core.Charge]:
    """The schedule's settled occurrences, newest first, at most HISTORY."""
    from purser import schedules as schedules_service

    pairs = session.execute(
        select(Match.expected_id, Match.posted_id)
        .join(Transaction, Transaction.id == Match.expected_id)
        .where(Match.state == "confirmed", Transaction.schedule_id == schedule.id)
    ).all()
    if not pairs:
        return []
    heads = schedules_service.chain_heads(session, [posted for _, posted in pairs])
    known_expected = {
        row.id
        for row in session.execute(
            select(Transaction.id).where(
                Transaction.id.in_([expected for expected, _ in pairs]),
                Transaction.schedule_pinned_at.is_not(None),
            )
        )
    } | set(
        session.execute(
            select(InstanceStatement.transaction_id).where(
                InstanceStatement.transaction_id.in_([expected for expected, _ in pairs])
            )
        ).scalars()
    )
    known_heads = {heads[posted] for expected, posted in pairs if expected in known_expected}
    rows = session.execute(
        select(Posting.transaction_id, Posting.account_id, Posting.amount, Transaction.date)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Transaction.id.in_(set(heads.values())),
            Transaction.status == "posted",
            Account.is_virtual.is_(False),
        )
        .order_by(Transaction.date.desc(), Transaction.created_at.desc(), Transaction.id)
    ).all()
    legs: dict[uuid.UUID, list[Any]] = {}
    for row in rows:
        legs.setdefault(row.transaction_id, []).append(row)
    out: list[core.Charge] = []
    for head, group in legs.items():
        own = next((r for r in group if r.account_id == schedule.account_id), None)
        far = next((r for r in group if r.account_id == schedule.counterparty_account_id), None)
        if own is not None:
            amount = Decimal(own.amount)
        elif far is not None:
            amount = -Decimal(far.amount)
        elif len(group) == 1:
            amount = Decimal(group[0].amount)
        else:
            continue
        out.append(core.Charge(amount=amount, known=head in known_heads))
        if len(out) >= HISTORY:
            break
    return out


def _cards(session: Session, schedule_id: uuid.UUID) -> list[Suggestion]:
    return list(
        session.execute(
            select(Suggestion).where(
                Suggestion.kind == suggestions_service.KIND_PRICE_CHANGE,
                Suggestion.fingerprint.startswith(
                    suggestions_service.price_change_prefix(schedule_id), autoescape=True
                ),
            )
        ).scalars()
    )


def check(
    session: Session, schedule: Schedule, *, actor_token_id: uuid.UUID | None = None
) -> Suggestion | None:
    """Raise, refresh or withdraw the schedule's price-change card. Returns
    the open card, if any."""
    scheduled = fixed_amount(schedule)
    price = (
        core.new_price(
            scheduled,
            charges(session, schedule),
            threshold=threshold(),
            confirm_after=confirm_after(),
        )
        if scheduled is not None
        and schedule.status == "active"
        and schedule.on_price_change == "alert"
        else None
    )
    fingerprint = (
        suggestions_service.price_change_fingerprint(schedule.id, price)
        if price is not None
        else None
    )
    for card in _cards(session, schedule.id):
        if card.status == suggestions_service.STATUS_OPEN and card.fingerprint != fingerprint:
            suggestions_service.withdraw_price_change(session, card, actor_token_id=actor_token_id)
    if price is None or scheduled is None:
        return None
    card, created = suggestions_service.upsert_price_change_suggestion(
        session,
        schedule=schedule,
        from_amount=scheduled,
        to_amount=price,
        occurrences=confirm_after(),
        actor_token_id=actor_token_id,
    )
    if created:
        payee = schedule.payee.name if schedule.payee is not None else schedule.name
        events.emit(
            session,
            type_="recurring.price_changed",
            entity_type="schedule",
            entity_id=schedule.id,
            payload={
                "schedule_id": str(schedule.id),
                "payee": payee,
                "old_estimate": str(scheduled),
                "new_estimate": str(price),
                "delta": str(abs(price) - abs(scheduled)),
                "fixed": True,
                "suggestion_id": str(card.id),
            },
        )
    return card if card.status == suggestions_service.STATUS_OPEN else None


def sync(session: Session, *, actor_token_id: uuid.UUID | None = None) -> int:
    """``check`` every schedule that has, or may need, a price-change card:
    the end of each matching pass. Returns the open cards."""
    # An open card names its schedule in its plain-text fingerprint prefix.
    with_cards = {
        uuid.UUID(fingerprint.split(":")[1])
        for fingerprint in session.execute(
            select(Suggestion.fingerprint).where(
                Suggestion.kind == suggestions_service.KIND_PRICE_CHANGE,
                Suggestion.status == suggestions_service.STATUS_OPEN,
            )
        ).scalars()
    }
    alerting = (
        (Schedule.status == "active")
        & (Schedule.amount_type == "fixed")
        & (Schedule.on_price_change == "alert")
    )
    schedules = session.execute(
        select(Schedule).where(alerting | Schedule.id.in_(with_cards) if with_cards else alerting)
    ).scalars()
    return sum(
        1 for schedule in list(schedules) if check(session, schedule, actor_token_id=actor_token_id)
    )
