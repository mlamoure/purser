"""Open expected rows a person acts on where they are listed (issue #1188,
decisions 231 and 232, DESIGN §5 "Late bill actions").

An open expected row (a schedule's occurrence, an entry made by hand, a file
import's uncleared row) that is late is listed in Needs attention as one of
two things (``attention_of``): an entry recorded after the fact
(``hand_entries.waits_for_the_bank``) is an **Unmatched entry**, every other
late row a **Late bill**. This module is what the person does with one from
that list:

- ``candidates``: the bank rows that could settle it, best first, in the
  automatic date window or a wider one;
- ``link``: settle it against the posted bank row the person picked;
- ``settle``: on an account with no bank feed, post it with the amount and
  date that were actually paid (refused where a bank feeds the account: the
  bank's row would count the payment a second time); on a loan or property
  with a feed, enter it as pending instead (decision 469);
- ``reschedule``: move this one row's date; the series keeps its slots;
- ``skip``: skip this occurrence, or cancel a one-time payment;
- ``remind``: leave it out of the list until the next ledger day.

Each action is an existing ledger primitive (``matching.manual_match``,
``ledger.update_transaction``, ``ledger.transition_status``) behind one
guard, ``_open``: the row is locked before its state is read, so a matching
pass after a sync, or a second click, either waits for this action or is
seen by it. The matcher's automatic pass never waits on a held row: it skips
it and takes it up on its next pass. A request for a row that is no longer
open changes nothing and raises ``AlreadySettled`` with what settled it
(``resolution``): 409 over REST, a tool error over MCP.

Nothing here changes what settles on its own: the automatic criteria stay
in ``purser.matching``.
"""

import uuid
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.orm import Session

from purser import (
    appsettings,
    audit,
    clock,
    due_entries,
    hand_entries,
    match_criteria,
    matching,
    schedule_timing,
    schedules,
)
from purser import ledger as ledger_service
from purser.admin import security
from purser.core import forecasting as core_forecasting
from purser.core import ledger as core
from purser.core import matching as core_matching
from purser.ledger import LedgerError
from purser.models import ApiToken, Match, Posting, Schedule, Transaction

# Which Needs attention type lists a late row.
LATE_BILL = "late_bill"
UNMATCHED_ENTRY = "unmatched_entry"

# What the money does, from the account the row is listed on.
PAYMENT = "payment"
INCOME = "income"
TRANSFER = "transfer"

# "Search more dates": each step is the farthest a bank row's date may be
# from the expected date, once the automatic window found nothing to pick.
SEARCH_STEPS = (30, 90, 365)
SEARCH_MAX_DAYS = SEARCH_STEPS[-1]
CANDIDATES_SHOWN = 25
# How many of a rule's slots ``next_date`` reads past this occurrence before
# it gives up (each one a slot already settled or skipped).
NEXT_DATE_SLOTS = 24

# What settled a row that is no longer open (``resolution``'s ``kind``).
MATCHED = "matched"
POSTED = "posted"
SKIPPED = "skipped"
CANCELLED = "cancelled"
REMOVED = "removed"
CHANGED = "changed"


class AlreadySettled(LedgerError):
    """The expected row is no longer open: nothing was changed.
    ``resolution`` says what settled it (ids and dates only; the read
    ``describe`` adds the payee and amount under the caller's disclosure)."""

    def __init__(self, tx_id: uuid.UUID, resolution: dict[str, Any]) -> None:
        self.transaction_id = tx_id
        self.resolution = resolution
        super().__init__(_settled_message(tx_id, resolution))


def _settled_message(tx_id: uuid.UUID, found: dict[str, Any]) -> str:
    kind = found["kind"]
    if kind == MATCHED:
        how = "automatically" if found.get("auto") else "by a person or an agent"
        what = f"it was matched {how} to bank transaction {found['transaction_id']}"
    elif kind == POSTED:
        what = f"it was recorded as {found['status']} on {found['date']}"
    elif kind == SKIPPED:
        what = "it was skipped"
    elif kind == CANCELLED:
        what = "it was cancelled"
    elif kind == REMOVED:
        what = "its schedule changed and no longer plans it"
    else:
        what = "it changed since it was listed"
    return f"expected transaction {tx_id} is no longer open: {what}; nothing was changed"


# ---------------------------------------------------------------------------
# What a row is
# ---------------------------------------------------------------------------


def reminded(tx: Transaction, today: date_type) -> bool:
    """The person asked to be reminded on a ledger day not reached yet."""
    return tx.remind_on is not None and tx.remind_on > today


def reminded_clause(today: date_type) -> ColumnElement[bool]:
    """``reminded`` as a WHERE clause on ``Transaction``."""
    return and_(Transaction.remind_on.is_not(None), Transaction.remind_on > today)


def attention_of(
    tx: Transaction,
    today: date_type,
    *,
    proposed: bool,
    waiting: bool = False,
    late: bool | None = None,
) -> str | None:
    """The Needs attention type that lists an open expected row on
    ``today``, or None: not late, held by a proposal (its review card lists
    it), or left out until a later ledger day. THE rule: the counts
    (``matching.late_expected_count``), the picture and the web app agree
    through it.

    An occurrence its schedule entered (``entry_terms``, decision 250) is
    an Unmatched entry once it has waited for its bank row
    (``waiting``: ``due_entries.waiting_for_bank``) past the same window
    as an entry recorded after the fact, the entry match window plus 2 days
    (#1453, decision 398); one no bank row can come for (no bank feed) is
    never listed.

    A recorded transfer uses the affected account's transfer reminder (#1884).

    A manual transaction or transfer no feed sends a bank row for is never
    listed, whether it was entered after the fact or ahead of its date
    (``hand_entries.is_late``, decision 461)."""
    from purser import transfers

    if (
        proposed
        or reminded(tx, today)
        or (tx.status in matching.MATCHABLE_STATUSES and transfers.is_transfer(tx))
    ):
        return None
    if tx.entry_terms is not None:
        return UNMATCHED_ENTRY if waiting and entered_late(tx, today) else None
    if not (hand_entries.is_late(tx, today) if late is None else late):
        return None
    if hand_entries.waits_for_the_bank(tx) or matching._pending_transfer(tx):
        return UNMATCHED_ENTRY
    return LATE_BILL


def entered_late(tx: Transaction, today: date_type) -> bool:
    """An entered occurrence dated further back than the entry match window
    plus 2 days (``hand_entries.grace_days``): its bank row would have come
    by now (#1453). ``matching.late_expected_count`` says it in SQL."""
    window_days = int((tx.entry_terms or {}).get("timing_late_days", 0))
    return (today - tx.date).days > max(window_days, hand_entries.grace_days())


def is_open(session: Session, tx: Transaction) -> bool:
    """Open for the actions here: open for the matcher (``matching.is_open``,
    a pending manual transfer with no bank row behind it included), and not
    an occurrence its schedule entered, which only a bank row can match."""
    return tx.entry_terms is None and matching.is_open(session, tx)


def flow_of(tx: Transaction, leg: Posting | None) -> str:
    """Payment, income or transfer, seen from the leg the row is listed on."""
    from purser import transfers

    if transfers.is_transfer(tx):
        return TRANSFER
    return INCOME if leg is not None and Decimal(leg.amount) > 0 else PAYMENT


def connected(tx: Transaction) -> bool:
    """Whether a bank's row can come for it: one of its accounts has a bank
    feed. With none, the person settles it by saying what was paid."""
    return any(p.account.connection_id is not None for p in matching._real_legs(tx))


def refuse_bank_fed(tx: Transaction) -> None:
    """Mark paid and Post refuse an entry one of whose accounts has a bank
    feed (#1609): its bank row will come, and would count the money twice."""
    if connected(tx):
        raise LedgerError(
            "one of this entry's accounts has a bank feed; find and link its payment instead"
        )


def one_time(schedule: Schedule | None) -> bool:
    """No series behind it: no schedule, or a one-time one."""
    return schedule is None or core_forecasting.is_once(schedule.rrule)


def next_date(session: Session, tx: Transaction, schedule: Schedule | None) -> date_type | None:
    """The date the series comes next after this occurrence: the first later
    slot that is still open (its instance's own date when it has one), read
    through at most ``NEXT_DATE_SLOTS`` settled or skipped slots. None for a
    row with no series, a schedule that is not active, and a rule with
    nothing left."""
    if schedule is None or schedule.status != "active" or one_time(schedule):
        return None
    after = tx.occurrence_date or tx.date
    holders = {
        slot: (status, day)
        for slot, status, day in session.execute(
            select(Transaction.occurrence_date, Transaction.status, Transaction.date).where(
                Transaction.schedule_id == schedule.id,
                Transaction.occurrence_date > after,
            )
        ).all()
    }
    calendar = (
        schedule_timing.load(session, [schedule])[schedule.id] if schedule.timing_varies else None
    )
    slots = core_forecasting.occurrences_after(schedule.rrule, dtstart=schedule.dtstart, day=after)
    for _, slot in zip(range(NEXT_DATE_SLOTS), slots, strict=False):
        held = holders.get(slot)
        if held is None:
            return calendar.due(slot) if calendar is not None else slot
        if held[0] == core.Status.EXPECTED.value:
            return held[1]
    return None


def _amount(leg: Posting | None) -> Decimal | None:
    return Decimal(leg.amount) if leg is not None else None


def resolution(session: Session, tx: Transaction) -> dict[str, Any] | None:
    """What settled a row that is no longer open, or None while it is open.

    ``kind``: ``matched`` (a bank row settled it: ``transaction_id`` is the
    row that stands for that bank line now, with its date, amount and text,
    and ``auto`` says the matcher decided it), ``posted`` (it was recorded
    as paid, or is counted as pending; every row that counts reads so, a
    file import's uncleared row marked paid included: it keeps origin
    ``import``, and nothing here needs to tell it from a bank row),
    ``skipped`` / ``cancelled`` (voided by a person or an agent: an
    occurrence of a series, or a one-time payment), ``removed`` (its
    schedule changed and released the slot) or ``changed`` (anything else,
    such as a match that was undone since: the open copy is listed in its
    place)."""
    if is_open(session, tx):
        return None
    if tx.status != core.Status.VOID.value:
        leg = matching.listed_leg(session, tx)
        return {
            "kind": POSTED,
            "status": tx.status,
            "transaction_id": tx.id,
            "date": tx.date,
            "amount": _amount(leg),
            "payee": tx.payee.name if tx.payee else None,
            "description": tx.description,
        }
    if tx.superseded_by is not None:
        match = session.execute(
            select(Match).where(Match.expected_id == tx.id, Match.state == "confirmed")
        ).scalar_one_or_none()
        if match is None:
            return {"kind": CHANGED}
        from purser import lineage

        current = lineage.current_rows(session, [match.posted_id]).get(
            match.posted_id, match.posted_id
        )
        row = matching._load_tx(session, current)
        listed = matching.listed_leg(session, tx)
        leg = (
            matching._perspective_leg(row, listed.account_id) if listed is not None else None
        ) or matching._perspective_leg(row, None)
        return {
            "kind": MATCHED,
            "auto": match.decided_by is None,
            "transaction_id": row.id,
            "date": row.date,
            "amount": _amount(leg),
            "payee": row.payee.name if row.payee else None,
            "description": row.description,
        }
    if tx.schedule_id is None:
        return {"kind": CANCELLED}
    if tx.occurrence_date is None:
        return {"kind": REMOVED}
    schedule = session.get(Schedule, tx.schedule_id)
    return {"kind": CANCELLED if one_time(schedule) else SKIPPED}


def describe(session: Session, tx_id: uuid.UUID) -> dict[str, Any]:
    """Everything the actions need to show for one expected row: what it is
    (account, payee, date, amount, flow), which actions fit (``connected``,
    ``one_time``, ``recurring``), the series' ``next_date``, the ledger day
    the date choices count from, and ``resolution`` once it is no longer
    open."""
    tx = matching._load_tx(session, tx_id)
    today = clock.ledger_today()
    schedule = session.get(Schedule, tx.schedule_id) if tx.schedule_id else None
    leg = matching.listed_leg(session, tx)
    others = [p for p in matching._real_legs(tx) if leg is None or p.id != leg.id]
    open_ = is_open(session, tx)
    can_match = matching.is_open(session, tx)
    # An entered occurrence: only finding its bank row applies (#1453).
    entered = can_match and tx.entry_terms is not None
    proposed = (open_ or entered) and (
        session.execute(
            select(Match.id).where(Match.expected_id == tx.id, Match.state == "proposed")
        ).first()
        is not None
    )
    flow = flow_of(tx, leg)
    window = schedule_timing.window_for(session, tx, schedule) if open_ or entered else None
    late = hand_entries.is_late(tx, today, window=window)
    if flow == TRANSFER and tx.status in matching.MATCHABLE_STATUSES:
        from purser import transfer_clearing

        projection = transfer_clearing.read(session, [tx], today).get(tx.id)
        late = projection is not None and projection.overdue_count > 0
    return {
        "transaction_id": tx.id,
        "open": open_,
        "can_match": can_match,
        "status": tx.status,
        "account_id": leg.account_id if leg else None,
        "account_name": leg.account.name if leg else None,
        "currency": leg.currency.strip() if leg else None,
        "counterparty_name": others[0].account.name if flow == TRANSFER and others else None,
        "payee": tx.payee.name if tx.payee else None,
        "description": tx.description,
        "date": tx.date,
        "amount": _amount(leg),
        "flow": flow,
        "connected": connected(tx),
        "schedule_id": tx.schedule_id,
        "one_time": one_time(schedule),
        "recurring": schedule is not None and not one_time(schedule),
        "next_date": next_date(session, tx, schedule) if open_ else None,
        "hand_entry": hand_entries.is_hand_entry(tx),
        # As the unmatched report says it, entered occurrences included.
        "late": (open_ or entered) and late,
        "attention": (
            attention_of(
                tx,
                today,
                proposed=proposed,
                waiting=entered and tx.id in due_entries.waiting_for_bank(session, [tx]),
                late=late,
            )
            if open_ or entered
            else None
        ),
        "remind_on": tx.remind_on if open_ and reminded(tx, today) else None,
        "change_note": tx.change_note,
        "ledger_today": today,
        "resolution": resolution(session, tx),
    }


# ---------------------------------------------------------------------------
# Find payment: the bank rows that could settle it
# ---------------------------------------------------------------------------


def automatic_days(
    session: Session, tx: Transaction, *, window: schedule_timing.Window | None = None
) -> int:
    """The farthest a bank row's date may be from this row's and still be
    one the matcher considers on its own: the schedule's ``match_days`` for
    an occurrence, the household's entry match window for a row no schedule
    made (decision 222)."""
    window = window or schedule_timing.window_for(session, tx)
    if window is not None:
        return max(window.early_days, window.late_days)
    if tx.schedule_id is not None:
        schedule = session.get(Schedule, tx.schedule_id)
        if schedule is not None:
            return int(schedule.match_days)
    return appsettings.entry_match_days()


def wider_days(days: int) -> int | None:
    """What "Search more dates" asks for after a search of ``days``."""
    return next((step for step in SEARCH_STEPS if step > days), None)


def candidates(
    session: Session, *, tx_id: uuid.UUID, days: int | None = None, account: str | None = None
) -> dict[str, Any]:
    """The bank rows that could settle an open expected row, best first.

    Eligible by the matcher's own pool (``matching._candidates_for``: a bank
    row or a merged transfer on one of the row's accounts that no live match
    holds, not voided, not a trade's cash), posted (a pending row can still
    change or vanish, so a person links only what the bank has posted), in
    the same direction and currency, and for a transfer between compatible
    accounts: exactly the rows ``link`` can settle it against. Dated at most
    ``days`` from the row (at most ``SEARCH_MAX_DAYS``). If omitted, start in
    the automatic window, then search 30 days if it contains neither an
    exact amount nor a row that meets the bank text rule. Partial payee
    agreement only affects the order. A rejected proposal's row and a row without
    the schedule's bank text are listed too: both keep a row
    from settling on its own, and neither binds a person's own choice.

    Ranked for a person to compare (``core.matching.search_rank``): a row of
    exactly the amount first, then payee agreement, closest amount and
    nearest date. Each row says how far it is from the expected row
    (``days_apart``, ``amount_difference``, both posted minus expected) and
    whether it is inside the automatic window. At most ``CANDIDATES_SHOWN``
    rows; ``truncated`` says more were found."""
    tx = matching._load_tx(session, tx_id)
    if not matching.is_open(session, tx):
        found = resolution(session, tx)
        assert found is not None
        raise AlreadySettled(tx.id, found)
    timing = schedule_timing.window_for(session, tx)
    automatic = automatic_days(session, tx, window=timing)
    searched = automatic if days is None else days
    if not 0 <= searched <= SEARCH_MAX_DAYS:
        raise LedgerError(f"days must be between 0 and {SEARCH_MAX_DAYS}")

    schedule = session.get(Schedule, tx.schedule_id) if tx.schedule_id else None
    if schedule is not None:
        payee = schedules.schedule_payee(schedule)
    else:
        payee = tx.payee.name if tx.payee else tx.description
    payee_rule = matching._payee_rule(session, tx)
    claimed = ledger_service.trade_cash_lineage_set(session)
    next_days = wider_days(searched) if days is None else None
    # Read the eligible bank rows once. Loading both windows together avoids
    # walking the ledger's bank lineage again when the first has no good fit.
    pools = list(matching.candidate_pools(session, tx, claimed, days=next_days or searched))
    if account is not None:
        account_id = ledger_service.resolve_account(session, account).id
        pools = [(leg, pool) for leg, pool in pools if leg.account_id == account_id]
    account_names = {leg.account_id: leg.account.name for leg in matching._real_legs(tx)}

    def search(window: int, *, exact_window: bool = False) -> tuple[list[dict[str, Any]], bool]:
        ranked: dict[uuid.UUID, tuple[tuple[bool, bool, Decimal, int], dict[str, Any]]] = {}
        exact_or_full = False
        for leg, pool in pools:
            ei = matching._match_input(tx, leg.account_id)
            if ei is None:
                continue
            side = (
                core_matching.TransferSide(account_names[ei.counterparty_account_id], ei.amount > 0)
                if ei.counterparty_account_id is not None
                else None
            )
            posted = [
                row
                for row in pool
                if row.status == core.Status.POSTED.value
                and (
                    timing.includes(row.date)
                    if exact_window and timing is not None
                    else abs((row.date - tx.date).days) <= window
                )
            ]
            sent = matching.bank_text_rows(session, posted) if payee_rule is not None else {}
            for row in posted:
                ci = matching._match_input(row, leg.account_id)
                if ci is None or not core_matching.compatible(ei, ci):
                    continue
                linked = True if side and ci.counterparty_account_id is not None else None
                agreement = max(
                    match_criteria.search_payee_agreement(
                        payee_rule, payee, side, text, linked=linked
                    )
                    for text in sent.get(row.id, [row])
                )
                exact_or_full |= ci.amount == ei.amount or (
                    agreement == match_criteria.SearchPayeeAgreement.FULL
                )
                rank = core_matching.search_rank(
                    ei, ci, payee_agreed=agreement != match_criteria.SearchPayeeAgreement.NONE
                )
                if row.id in ranked and ranked[row.id][0] <= rank:
                    continue
                gap = (row.date - tx.date).days
                ranked[row.id] = (
                    rank,
                    {
                        "transaction_id": row.id,
                        "account_id": leg.account_id,
                        "account_name": leg.account.name,
                        "date": row.date,
                        "amount": ci.amount,
                        "payee": row.payee.name if row.payee else None,
                        "description": row.description,
                        "status": row.status,
                        "days_apart": gap,
                        "amount_difference": ci.amount - ei.amount,
                        "in_automatic_window": (
                            timing.includes(row.date)
                            if timing is not None
                            else abs(gap) <= automatic
                        ),
                    },
                )
        ordered = sorted(ranked.values(), key=lambda pair: (pair[0], pair[1]["transaction_id"]))
        return [row for _, row in ordered], exact_or_full

    ordered, exact_or_full = search(searched, exact_window=days is None)
    if next_days is not None and not exact_or_full:
        searched = next_days
        ordered, _ = search(searched)
    return {
        "transaction_id": tx.id,
        "days": searched,
        "automatic_days": automatic,
        "wider_days": wider_days(searched),
        "rows": ordered[:CANDIDATES_SHOWN],
        "truncated": len(ordered) > CANDIDATES_SHOWN,
    }


# ---------------------------------------------------------------------------
# The actions
# ---------------------------------------------------------------------------


def _open(
    session: Session,
    tx_id: uuid.UUID,
    token: ApiToken,
    what: str,
    *,
    allow_entered: bool = False,
    edits_date: bool = False,
    enters: bool = False,
) -> Transaction:
    """The row, locked and read afresh, when it is still open; else
    ``AlreadySettled``. Every action starts here: the lock is the one a
    match decision and the status funnel take on an expected row
    (``ledger.lock_transaction``), so whichever of two writers comes second
    sees what the first did."""
    if not security.can_write(token.scopes):
        raise LedgerError(f"{what} requires write scope")
    candidate = ledger_service.get_transaction(session, tx_id)
    if due_entries.is_plan(candidate) and candidate.schedule_id is not None:
        # A date edit can enter the occurrence, and so does posting it when its
        # schedule has lines (decision 308): both write to the entry's accounts.
        if edits_date or (
            enters
            and (
                due_entries.has_lines(session, candidate.schedule_id)
                or due_entries.stays_pending(session, candidate)
            )
        ):
            due_entries.lock_entry_accounts(session, candidate)
        due_entries.lock_schedule(session, candidate.schedule_id)
    tx = ledger_service.lock_transaction(session, tx_id)
    open_for_action = matching.is_open(session, tx) if allow_entered else is_open(session, tx)
    if not open_for_action:
        found = resolution(session, tx)
        assert found is not None
        raise AlreadySettled(tx.id, found)
    return tx


def link(session: Session, *, tx_id: uuid.UUID, posted_id: uuid.UUID, token: ApiToken) -> Match:
    """Settle the expected row against the bank row the person picked: the
    explicit ``match`` (``matching.manual_match``), which pairs any two rows
    on a shared account in the same direction, however far apart their
    dates or amounts. The bank row is locked with its whole bank line, as
    every match decision locks it, and must be posted. A bank row another
    match took meanwhile is refused in words (422): the candidates are read
    again."""
    matching.lock_entry_account(session, ledger_service.get_transaction(session, tx_id))
    _open(session, tx_id, token, "matching", allow_entered=True)
    matching.lock_bank_line(session, posted_id)
    bank_row = ledger_service.lock_transaction(session, posted_id)
    if bank_row.status != core.Status.POSTED.value:
        raise LedgerError("the selected transaction must be posted to link a payment")
    return matching.manual_match(session, expected_id=tx_id, posted_id=posted_id, token=token)


def settle(
    session: Session,
    *,
    tx_id: uuid.UUID,
    token: ApiToken,
    amount: Decimal | None = None,
    date: date_type | None = None,
) -> Transaction:
    """Record the expected row as paid, with what was actually paid: Mark
    paid, Mark received and Record transfer on an account no bank feeds.

    ``amount`` (the leg on the account the row is listed on, signed as the
    row shows it) and ``date`` replace the planned ones when they differ, by
    the ordinary in-place edit (a transfer moves both legs, direction
    fixed); then the row itself is posted. One database transaction under
    the row's lock: it happens once, whole, or not at all, and a second
    request finds the row no longer open.

    On a loan or property with a feed a planned occurrence is entered as
    pending instead of posted (``due_entries.stays_pending``).

    Refused in words (422): a row on any other account a bank feeds (its
    payment is found and linked, or the bank's row would count it twice), a planned
    occurrence with a proposed match (decided first), a date after the
    ledger day (it has not been paid yet), and an amount that would turn a
    payment into a deposit or the reverse."""
    tx = _open(
        session, tx_id, token, "posting a transaction", edits_date=date is not None, enters=True
    )
    enters = due_entries.is_plan(tx) and due_entries.stays_pending(session, tx)
    if enters:
        due_entries.refuse_proposed(session, tx)
    else:
        refuse_bank_fed(tx)
    if (date or tx.date) > clock.ledger_today():
        raise LedgerError("the actual payment date must be today or earlier")
    leg = matching.listed_leg(session, tx)
    if (
        amount is not None
        and leg is not None
        and leg.amount  # with none planned yet, the edit below checks it
        and core.quantize(amount) * leg.amount <= 0
    ):
        raise LedgerError("the actual amount must keep the planned direction of the payment")
    new_amount = None
    if amount is not None and (leg is None or core.quantize(amount) != Decimal(leg.amount)):
        new_amount = amount
    new_date = date if date is not None and date != tx.date else None
    if new_amount is not None or new_date is not None:
        ledger_service.update_transaction(
            session,
            tx_id=tx.id,
            token=token,
            amount=new_amount,
            date=new_date,
            account_ref=str(leg.account_id) if new_amount is not None and leg is not None else None,
        )
    if enters:
        # A date edit can have entered it already.
        return (
            due_entries.enter(session, tx_id=tx.id, token=token) if tx.entry_terms is None else tx
        )
    return ledger_service.transition_status(
        session, tx_id=tx.id, new_status=core.Status.POSTED, token=token
    )


def reschedule(
    session: Session, *, tx_id: uuid.UUID, date: date_type, token: ApiToken, note: str | None = None
) -> Transaction:
    """Move this one row to ``date`` (Change expected date). The ordinary
    in-place edit: a schedule's occurrence keeps its slot
    (``occurrence_date``) and is pinned, so the rule neither moves it back
    nor makes a second instance, and every other occurrence is untouched.
    The forecast and the matcher both read the row's date, so both follow.
    A note can also confirm the existing date without moving the row."""
    tx = _open(session, tx_id, token, "editing a transaction", edits_date=True)
    new_date = date if date != tx.date else None
    if new_date is None and note is None:
        return tx
    return ledger_service.update_transaction(
        session, tx_id=tx.id, token=token, date=new_date, change_note=note
    )


def skip(
    session: Session, *, tx_id: uuid.UUID, token: ApiToken, schedule_only: bool = False
) -> Transaction:
    """Skip this occurrence, or cancel a one-time payment: the row is voided
    through the status funnel. A schedule's slot stays filled, so the
    occurrence does not come back and the series goes on; a one-time
    schedule is finished (decision 211)."""
    tx = _open(session, tx_id, token, "skipping a transaction")
    if schedule_only and tx.schedule_id is None:
        raise LedgerError("not a live schedule instance")
    return ledger_service.transition_status(
        session, tx_id=tx.id, new_status=core.Status.VOID, token=token
    )


def remind(session: Session, *, tx_id: uuid.UUID, token: ApiToken) -> Transaction:
    """Remind me tomorrow: Needs attention leaves the row out until the next
    ledger day. Only ``remind_on`` is written (audited
    ``transaction.remind``): the row's date, amount, pin, slot and matches
    are untouched, so the forecast and the matcher see it exactly as
    before."""
    tx = _open(session, tx_id, token, "setting a reminder")
    until = clock.ledger_today() + timedelta(days=1)
    before = tx.remind_on
    if before == until:
        return tx
    tx.remind_on = until
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id,
        action="transaction.remind",
        entity_type="transaction",
        entity_id=tx.id,
        before={"remind_on": before.isoformat() if before else None},
        after={"remind_on": until.isoformat()},
    )
    return tx
