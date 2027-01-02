"""Evidence and independent certainty on existing schedule occurrences (#512).

The ledger remains authoritative for current values and actual cash movements.
Original snapshots are immutable; encrypted history keeps superseded evidence.
Read paths never manufacture evidence or write metadata.
"""

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from purser import audit, clock, due_entries, schedule_timing
from purser.admin import security
from purser.core import amounts, certainty, cycles, forecasting
from purser.core.ledger import Status
from purser.ledger import LedgerError
from purser.models import (
    ApiToken,
    InstanceCertainty,
    InstanceStatement,
    Match,
    Schedule,
    SlotCertainty,
    Transaction,
)

if TYPE_CHECKING:
    from purser.schedule_amounts import PlannedAmount

DIMENSIONS = ("amount", "date")
EVIDENCE_KEYS = ("state", "value", "source", "as_of", "note", "set_by", "set_at")
# pg_advisory_xact_lock(SLOT_LOCK, hashtext(schedule_id)): serializes a slot
# evidence write with the slot materializing (#518), so evidence never strands.
SLOT_LOCK = 1347773013


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["estimated", "confirmed"]
    source: Literal[
        "history", "statement", "payroll", "invoice", "approval", "user", "agent", "other"
    ]
    as_of: date
    note: str = Field(min_length=1, max_length=500)


class AmountEvidence(Evidence):
    value: Decimal | None = Field(default=None, max_digits=20, decimal_places=4)


class DateEvidence(Evidence):
    value: date | None = None


class CertaintyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: AmountEvidence | None = None
    date: DateEvidence | None = None
    clear: list[Literal["amount", "date"]] = Field(
        default_factory=list,
        description="dimensions whose evidence returns to the rule's; values are untouched",
    )


def amount_of(tx: Transaction, schedule: Schedule) -> Decimal:
    leg = next((p for p in tx.postings if p.account_id == schedule.account_id), None)
    if leg is None:
        raise LedgerError("occurrence no longer has the schedule account's leg")
    return Decimal(leg.amount)


def awaits_bank(tx: Transaction) -> bool:
    """An occurrence entered in the register, waiting for the bank."""
    return (
        tx.schedule_id is not None
        and tx.entry_terms is not None
        and tx.status == Status.PENDING
        and tx.superseded_by is None
    )


def rule_states(schedule: Schedule) -> tuple[str, str]:
    """The amount and date states a schedule's rule gives its occurrences:
    what the person declared, never where the schedule came from (#709,
    decision 144). A detected pattern is inferred while it is only a
    suggestion; once accepted, its rule is as declared as one they typed in
    (``source`` is provenance only, #347). A date is an estimate only when
    the schedule's timing varies; ``date_type`` decides nothing (#1901)."""
    # A card payment sized from its statement cycle is an estimate (#674),
    # unless a person typed the amount.
    typed = schedule.payment_amount == cycles.PAYMENT_MINIMUM_DUE and schedule.amount is not None
    sized = schedule.payment_amount is not None or schedule.amount_type == "estimated"
    return (
        "estimated" if sized and not typed else "confirmed",
        "estimated" if schedule.timing_varies else "confirmed",
    )


def _payments_read(schedule: Schedule) -> int:
    """How many past payments the schedule's estimate reads."""
    basis = forecasting.EstimateBasis(schedule.estimate_basis or "rolling_avg_3")
    return forecasting.payments_read(basis, schedule.estimate_window)


def amount_set(row: InstanceCertainty | None, amount: Decimal | None) -> bool:
    """Whether a person or their agent set this occurrence's amount, and it is
    still that amount: the mark an edit leaves, or the one new evidence with
    its own value leaves."""
    if row is None or (row.amount_state is not None and row.amount_value != amount):
        return False
    return row.amount_overridden is True or (
        row.amount_state is not None and row.amount_note == schedule_timing.DATE_OVERRIDE_NOTE
    )


def own_amount(
    schedule: Schedule,
    amount: Decimal,
    row: InstanceCertainty | SlotCertainty | None,
    *,
    tx: Transaction | None = None,
    statement: InstanceStatement | None = None,
) -> amounts.Source | None:
    """Where the amount comes from when it is this payment's own and has not
    changed since: confirmed, set by a person or their agent, recorded from a
    statement for it, or taken from the bank. None: the schedule's."""
    if held(row, "amount", amount):
        assert row is not None
        return amounts.RECORDED if row.amount_source == "statement" else amounts.SET
    if isinstance(row, InstanceCertainty) and amount_set(row, amount):
        return amounts.SET
    if tx is not None and (tx.entry_terms or {}).get("amount_adopted"):
        return amounts.BANK  # one side of an entered transfer took the bank's amount
    if tx is not None and statement is not None and _is_statement(schedule, statement, tx):
        return amounts.RECORDED
    return None


def amount_answer(
    schedule: Schedule,
    amount: Decimal | None,
    row: InstanceCertainty | SlotCertainty | None,
    *,
    figure: "PlannedAmount | None",
    tx: Transaction | None = None,
    statement: InstanceStatement | None = None,
) -> tuple[bool, str | None]:
    """The one rule for what is marked as an estimate, and the words that say
    where the amount comes from (#1901, decisions 504 and 508): known when the
    amount is the payment's own, otherwise what the schedule says. An
    entered payment keeps what the schedule said when it was entered. A note
    that calls an amount an estimate is shown and never decides. ``figure`` is
    the slot's (``schedule_amounts``); without one, a payment that is done
    with, the kind of schedule decides and there are no words."""
    if amount is None:
        return True, None
    own = own_amount(schedule, amount, row, tx=tx, statement=statement)
    if own is not None:
        return False, own.text
    entered = (tx.entry_terms or {}).get("amount_answer") if tx is not None else None
    if entered is not None:
        return entered["estimated"], entered["source"]
    if figure is not None:
        return figure.answer(amount)
    return rule_states(schedule)[0] == "estimated", None


def _is_statement(schedule: Schedule, statement: InstanceStatement, tx: Transaction) -> bool:
    from purser import schedules

    payment = schedules.statement_payment(schedule, statement)
    return any(abs(Decimal(p.amount)) == payment for p in tx.postings)


def date_state(schedule: Schedule, tx: Transaction, row: InstanceCertainty | None) -> str:
    """A payment's date is an estimate while its schedule's timing varies and
    nobody set, confirmed or entered this one."""
    if rule_states(schedule)[1] == "confirmed" or not due_entries.is_plan(tx):
        return "confirmed"
    if row is not None and (
        held(row, "date", tx.date)
        or schedule_timing.date_pin(
            due=tx.date,
            pinned=tx.schedule_pinned_at,
            value=row.date_value,
            set_at=row.date_set_at,
            note=row.date_note,
        )
    ):
        return "confirmed"
    return "estimated"


def _basis(schedule: Schedule) -> str:
    if schedule.payment_amount is not None:
        return "statement_cycle"  # a card payment sized from its statement cycle (#674)
    return schedule.estimate_basis or "fixed"


def evidence_ids(session: Session, rows: Sequence[Transaction]) -> dict[uuid.UUID, uuid.UUID]:
    """The row that holds each occurrence's certainty and card statement:
    itself, or, for a revision that has none (a correction, a restored void),
    the newest revision of the same occurrence that does (#1604). The evidence
    stays on the row it was given to. The newest, because a reopened occurrence
    has its own, which may have changed or been cleared since. One row for
    both, so a statement cleared there is not found again on an earlier one."""
    out = {tx.id: tx.id for tx in rows}
    revised = [tx for tx in rows if tx.stable_id != tx.id]
    if revised:
        own = set(
            session.scalars(
                select(InstanceCertainty.transaction_id).where(
                    InstanceCertainty.transaction_id.in_([tx.id for tx in revised])
                )
            )
        )
        revised = [tx for tx in revised if tx.id not in own]
    if revised:
        newest: dict[tuple[uuid.UUID, uuid.UUID | None], uuid.UUID] = {}
        for held_by, stable_id, schedule_id in session.execute(
            select(InstanceCertainty.transaction_id, Transaction.stable_id, Transaction.schedule_id)
            .join(Transaction, Transaction.id == InstanceCertainty.transaction_id)
            .where(Transaction.stable_id.in_([tx.stable_id for tx in revised]))
            .order_by(Transaction.created_at.desc(), Transaction.id.desc())
        ):
            newest.setdefault((stable_id, schedule_id), held_by)
        for tx in revised:
            out[tx.id] = newest.get((tx.stable_id, tx.schedule_id), tx.id)
    return out


def evidence_id(session: Session, tx: Transaction) -> uuid.UUID:
    return evidence_ids(session, [tx])[tx.id]


def amount_answers(
    session: Session, rows: Sequence[Transaction], perspective_id: uuid.UUID | None = None
) -> dict[uuid.UUID, tuple[bool, str | None]]:
    """Whether each payment a schedule still waits for on a page (planned, or
    entered and waiting for the bank) shows an estimate, and where its amount
    comes from, by transaction id; ``describe``'s answer, with one read for the
    page and one of each schedule's figures. Other rows are absent.
    Seen from an ``[Account]`` line's account the amount is the line's own,
    which the schedule fixes."""
    from purser import schedule_amounts

    waiting = [tx for tx in rows if due_entries.is_plan(tx) or awaits_bank(tx)]
    if not waiting:
        return {}
    schedules = {
        s.id: s
        for s in session.scalars(
            select(Schedule).where(Schedule.id.in_({tx.schedule_id for tx in waiting}))
        )
    }
    held_by = evidence_ids(session, waiting)
    holders = set(held_by.values())
    evidence = {
        row.transaction_id: row
        for row in session.scalars(
            select(InstanceCertainty).where(InstanceCertainty.transaction_id.in_(holders))
        )
    }
    statements = {
        row.transaction_id: row
        for row in session.scalars(
            select(InstanceStatement).where(InstanceStatement.transaction_id.in_(holders))
        )
    }
    figures = schedule_amounts.figures(session, waiting, schedules)
    out: dict[uuid.UUID, tuple[bool, str | None]] = {}
    for tx in waiting:
        assert tx.schedule_id is not None
        schedule = schedules[tx.schedule_id]
        leg = next((p for p in tx.postings if p.account_id == schedule.account_id), None)
        if (
            leg is not None
            and perspective_id is not None
            and perspective_id not in (schedule.account_id, schedule.counterparty_account_id)
        ):
            out[tx.id] = False, None
            continue
        holder = held_by[tx.id]
        out[tx.id] = amount_answer(
            schedule,
            Decimal(leg.amount) if leg is not None else None,
            evidence.get(holder),
            figure=figures.get(tx.id),
            tx=tx,
            statement=statements.get(holder),
        )
    return out


def next_due_estimated(session: Session, schedules: Sequence[Schedule]) -> set[uuid.UUID]:
    """The schedules whose next due date is an estimate, with one read for the
    list; a payment not planned yet takes its schedule's answer."""
    varying = {s.id: s for s in schedules if s.next_due is not None and s.timing_varies}
    if not varying:
        return set()
    rows = session.execute(
        select(Transaction, InstanceCertainty)
        .join(Schedule, Schedule.id == Transaction.schedule_id)
        .outerjoin(InstanceCertainty, InstanceCertainty.transaction_id == Transaction.id)
        .where(
            Transaction.schedule_id.in_(varying),
            Transaction.date == Schedule.next_due,
            Transaction.status == Status.EXPECTED,
            Transaction.superseded_by.is_(None),
        )
    ).all()
    known = {
        tx.schedule_id
        for tx, row in rows
        if tx.schedule_id is not None
        and date_state(varying[tx.schedule_id], tx, row) == "confirmed"
    }
    return set(varying) - known


def ensure(
    session: Session, tx: Transaction, *, inherit: InstanceCertainty | None = None
) -> InstanceCertainty:
    """Capture before the first mutation; rematerialized slots inherit their original.
    ``inherit`` gives ``tx`` a row of its own (``clone``)."""
    row = session.get(InstanceCertainty, tx.id if inherit is not None else evidence_id(session, tx))
    if row is not None:
        return row
    schedule = session.get(Schedule, tx.schedule_id)
    if schedule is None:
        raise LedgerError("not a schedule occurrence")
    slot = tx.occurrence_date or tx.date
    if inherit is None:
        inherit = session.scalar(
            select(InstanceCertainty)
            .where(
                InstanceCertainty.schedule_id == schedule.id,
                InstanceCertainty.occurrence_date == slot,
            )
            .order_by(InstanceCertainty.original_at)
            .limit(1)
        )
    row = InstanceCertainty(
        transaction_id=tx.id, schedule_id=schedule.id, occurrence_date=slot, amount_overridden=False
    )
    if inherit is not None:
        for key in (
            "original_amount",
            "original_date",
            "original_amount_basis",
            "original_date_basis",
            "original_window",
            "original_backfilled",
            "original_at",
            "history",
        ):
            setattr(row, key, getattr(inherit, key))
    else:
        from purser import schedules

        actuals = schedules.matched_actuals(session, schedule)
        window = actuals[: _payments_read(schedule)]
        row.original_amount = amount_of(tx, schedule)
        row.original_date = tx.date
        row.original_amount_basis = _basis(schedule)
        row.original_date_basis = (
            "estimated" if rule_states(schedule)[1] == "estimated" else "fixed"
        )
        row.original_window = {
            "count": len(window),
            "from": min(d for _, d in window).isoformat() if window else None,
            "to": max(d for _, d in window).isoformat() if window else None,
            "as_of": clock.ledger_today().isoformat(),
            "source": schedule.source,
        }
        row.original_backfilled = False
        row.history = []
    _adopt_slot(session, row, tx, retain_original=inherit is not None)
    session.add(row)
    session.flush()
    return row


def lock_slots(session: Session, schedule_id: uuid.UUID) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(:ns, hashtext(:schedule))"),
        {"ns": SLOT_LOCK, "schedule": str(schedule_id)},
    )


def _copy(source: Any, target: Any, dimension: str) -> None:
    for key in EVIDENCE_KEYS:
        setattr(target, f"{dimension}_{key}", getattr(source, f"{dimension}_{key}"))


def _adopt_slot(
    session: Session, row: InstanceCertainty, tx: Transaction, *, retain_original: bool
) -> None:
    """A slot's projected evidence moves onto the instance that fills it (#518)."""
    slot = session.scalar(
        select(SlotCertainty).where(
            SlotCertainty.schedule_id == row.schedule_id,
            SlotCertainty.occurrence_date == row.occurrence_date,
            SlotCertainty.materialized_into.is_(None),
        )
    )
    if slot is None:
        return
    if not retain_original:
        original = slot.original
        row.original_amount = Decimal(original["amount"])
        row.original_date = date.fromisoformat(original["date"])
        row.original_amount_basis = original["amount_basis"]
        row.original_date_basis = original["date_basis"]
        row.original_window = original["window"]
        row.original_backfilled = original["backfilled"]
        row.original_at = datetime.fromisoformat(original["as_of"])
    for dimension in DIMENSIONS:
        _copy(slot, row, dimension)
    now = datetime.now(UTC)
    row.history = [
        *(slot.history or row.history or []),
        {"reason": "materialized", "at": now.isoformat(), "actor": None},
    ]
    slot.materialized_into = tx.id
    slot.materialized_at = now


def release(session: Session, tx: Transaction, *, reason: str, actor: uuid.UUID | None) -> None:
    """Before a slot is released, its instance's evidence returns to the slot,
    so the rematerialized instance carries it again (#518). Reset clears the
    evidence first, so nothing returns."""
    if tx.schedule_id is None or tx.occurrence_date is None:
        return
    row = session.get(InstanceCertainty, tx.id)
    if row is None:
        return
    slot = slot_row(session, tx.schedule_id, tx.occurrence_date)
    if slot is None:
        slot = SlotCertainty(
            schedule_id=tx.schedule_id,
            occurrence_date=tx.occurrence_date,
            original=describe(session, tx, figures={})["original"],
        )
        session.add(slot)
    _copy(row, slot, "amount")
    # A moved date is not the slot's: it stays in history, not as live evidence.
    if row.date_value == tx.occurrence_date:
        _copy(row, slot, "date")
    else:
        clear(slot, "date")
    slot.history = [
        *(row.history or []),
        {
            "reason": "released",
            "release_reason": reason,
            "transaction_id": str(tx.id),
            "at": datetime.now(UTC).isoformat(),
            "actor": str(actor) if actor else None,
            "amount": _explicit(row, "amount", row.amount_value),
            "date": _explicit(row, "date", row.date_value),
        },
    ]
    slot.materialized_into = None
    slot.materialized_at = None
    session.flush()


def held(
    row: InstanceCertainty | SlotCertainty | None, dimension: str, value: Decimal | date
) -> bool:
    return (
        row is not None
        and getattr(row, f"{dimension}_state") == "confirmed"
        and getattr(row, f"{dimension}_value") == value
    )


def protected(session: Session, tx: Transaction) -> bool:
    if tx.schedule_id is None:
        return False
    row = session.get(InstanceCertainty, tx.id)
    schedule = session.get(Schedule, tx.schedule_id)
    assert schedule is not None
    leg = next((p for p in tx.postings if p.account_id == schedule.account_id), None)
    return (leg is not None and held(row, "amount", Decimal(leg.amount))) or held(
        row, "date", tx.date
    )


def _explicit(
    row: InstanceCertainty | SlotCertainty | None, dimension: str, value: Decimal | date | None
) -> dict[str, Any] | None:
    if row is None or getattr(row, f"{dimension}_state") is None:
        return None
    # Evidence counts for the value it was given for; keep that value to show.
    stale = getattr(row, f"{dimension}_value") != value
    detail = {
        key: (
            v.isoformat()
            if isinstance(v, (date, datetime))
            else str(v)
            if isinstance(v, (Decimal, uuid.UUID))
            else v
        )
        for key in ("state", "value", "source", "as_of", "note", "set_by", "set_at")
        for v in [getattr(row, f"{dimension}_{key}")]
    }
    detail["value"] = str(value) if value is not None else None
    if detail["note"] == schedule_timing.DATE_OVERRIDE_NOTE:
        detail["note"] = None  # the mark an edit leaves, not a note someone wrote
    if stale:
        detail["evidence_value"] = str(getattr(row, f"{dimension}_value"))
    if dimension == "amount" and isinstance(row, InstanceCertainty):
        detail["value_overridden"] = row.amount_overridden if not stale else False
    return detail


def describe(
    session: Session,
    tx: Transaction,
    *,
    history: bool = False,
    figures: "Mapping[uuid.UUID, PlannedAmount] | None" = None,
) -> dict[str, Any]:
    """One occurrence's certainty. ``figures`` are the schedules' figures when
    the caller has read them for a list (``schedule_amounts.figures``)."""
    from purser import schedule_amounts

    schedule = session.get(Schedule, tx.schedule_id)
    if schedule is None:
        raise LedgerError("not a schedule occurrence")
    if figures is None:
        figures = schedule_amounts.figures(session, [tx], {schedule.id: schedule})
    leg = next((p for p in tx.postings if p.account_id == schedule.account_id), None)
    amount = Decimal(leg.amount) if leg is not None else None
    held_by = evidence_id(session, tx)
    row = session.get(InstanceCertainty, held_by)
    amount_detail = _explicit(row, "amount", amount)
    date_detail = _explicit(row, "date", tx.date)
    statement = session.get(InstanceStatement, held_by)
    if (
        amount_detail is None
        and amount is not None
        and statement is not None
        and _is_statement(schedule, statement, tx)
    ):
        amount_detail = {
            "value": str(amount),
            "source": "statement",
            "as_of": (statement.statement_date or statement.recorded_at.date()).isoformat(),
            "set_by": str(statement.recorded_by),
            "set_at": statement.recorded_at.isoformat(),
        }
    amount_detail = amount_detail or {
        "value": str(amount) if amount is not None else None,
        "source": _basis(schedule) if amount is not None else "account_leg_removed",
        "as_of": clock.ledger_today().isoformat(),
    }
    if row is not None:
        amount_detail.setdefault("value_overridden", row.amount_overridden)
    date_detail = date_detail or {
        "value": tx.date.isoformat(),
        "source": "recurrence_rule",
        "as_of": schedule.created_at.date().isoformat(),
    }
    estimated, source = amount_answer(
        schedule, amount, row, figure=figures.get(tx.id), tx=tx, statement=statement
    )
    amount_detail["state"] = "estimated" if estimated else "confirmed"
    date_detail["state"] = date_state(schedule, tx, row)
    state = certainty.status(amount_detail["state"], date_detail["state"])
    match = session.scalar(
        select(Match).where(Match.expected_id == tx.id, Match.state.in_(["proposed", "confirmed"]))
    )
    actual: dict[str, Any] | None = None
    if match is not None:
        from purser import ledger, schedules

        # What the bank row says now (a correction leaves the match on the row
        # it was decided on), as the estimate reads it (#1604).
        head_id = schedules.chain_heads(session, [match.posted_id])[match.posted_id]
        posted = ledger.get_transaction(session, head_id)
        leg = next((p for p in posted.postings if p.account_id == schedule.account_id), None)
        actual_amount = Decimal(leg.amount) if leg else None
        if actual_amount is None and schedule.counterparty_account_id is not None:
            other = next(
                (p for p in posted.postings if p.account_id == schedule.counterparty_account_id),
                None,
            )
            actual_amount = -Decimal(other.amount) if other else None
        actual = {
            "transaction_id": str(match.posted_id),
            "match_id": str(match.id),
            "match_state": match.state,
            "status": posted.status,
            "date": posted.date.isoformat(),
            "amount": str(actual_amount) if actual_amount is not None else None,
        }
        state = (
            "pending_review"
            if match.state == "proposed"
            else "matched"
            if posted.status == "posted"
            else "matched_pending"
        )
    original = None
    if row is not None:
        original = {
            "amount": str(row.original_amount),
            "date": row.original_date.isoformat(),
            "amount_basis": row.original_amount_basis,
            "date_basis": row.original_date_basis,
            "window": row.original_window,
            "as_of": row.original_at.isoformat(),
            "backfilled": row.original_backfilled,
        }
        if actual is not None and actual["amount"] is not None:
            actual["variance"] = certainty.variance(
                row.original_amount,
                row.original_date,
                Decimal(actual["amount"]),
                date.fromisoformat(actual["date"]),
            )
    return {
        "status": state,
        "amount_estimated": estimated,
        "amount_source": source,
        "date_estimated": date_detail["state"] == "estimated",
        "amount": amount_detail,
        "date": date_detail,
        "original": original,
        "actual": actual,
        **({"history": row.history or []} if history and row else {}),
    }


def remember(
    session: Session, tx: Transaction, *, reason: str, actor: uuid.UUID | None
) -> InstanceCertainty:
    row = ensure(session, tx)
    # Keep the then-current evidence and any actual link before an undo.
    current = describe(session, tx)
    row.history = [
        *(row.history or []),
        {
            "reason": reason,
            "at": datetime.now(UTC).isoformat(),
            "actor": str(actor) if actor else None,
            "amount": current["amount"],
            "date": current["date"],
            **({"actual": current["actual"]} if current["actual"] is not None else {}),
        },
    ]
    return row


def clear(row: InstanceCertainty | SlotCertainty, dimension: str) -> None:
    for key in EVIDENCE_KEYS:
        setattr(row, f"{dimension}_{key}", None)


def set_evidence(
    row: InstanceCertainty | SlotCertainty,
    dimension: str,
    evidence: Evidence,
    value: Decimal | date,
    token: ApiToken,
) -> None:
    for key, val in {
        "state": evidence.state,
        "value": value,
        "source": evidence.source,
        "as_of": evidence.as_of,
        "note": evidence.note.strip(),
        "set_by": token.id,
        "set_at": datetime.now(UTC),
    }.items():
        setattr(row, f"{dimension}_{key}", val)


def _validate(change: CertaintyUpdate, token: ApiToken) -> None:
    if not security.can_write(token.scopes):
        raise LedgerError("occurrence certainty requires write scope")
    if change.amount is None and change.date is None and not change.clear:
        raise LedgerError("supply amount and/or date evidence, or dimensions to clear")
    for dimension in change.clear:
        if getattr(change, dimension) is not None:
            raise LedgerError(f"{dimension} evidence cannot be both supplied and cleared")
    for evidence in (change.amount, change.date):
        if evidence is None:
            continue
        if not evidence.note.strip():
            raise LedgerError("evidence note must not be blank")
        if evidence.as_of > clock.ledger_today():
            raise LedgerError("evidence as_of cannot be in the future")
        if evidence.state == "confirmed" and evidence.source == "history":
            raise LedgerError("historical inference cannot confirm an occurrence")


def update(
    session: Session, *, tx_id: uuid.UUID, change: CertaintyUpdate, token: ApiToken
) -> dict[str, Any]:
    from purser import ledger, schedules

    _validate(change, token)
    candidate = ledger.get_transaction(session, tx_id)
    new_date = change.date.value if change.date else None
    if due_entries.is_plan(candidate) and candidate.schedule_id is not None:
        if new_date is not None:
            due_entries.lock_entry_accounts(session, candidate)
        due_entries.lock_schedule(session, candidate.schedule_id)
    tx = ledger.lock_transaction(session, tx_id)
    if tx.schedule_id is None or not due_entries.is_plan(tx):
        raise LedgerError("not a live schedule occurrence")
    schedule = schedules.get_schedule(session, tx.schedule_id)
    before = describe(session, tx)
    old_amount = amount_of(tx, schedule)
    row = remember(
        session,
        tx,
        reason="date_override" if new_date is not None else "certainty_update",
        actor=token.id,
    )
    date_chosen = schedule.timing_varies and schedule_timing.date_pin(
        due=tx.date,
        pinned=tx.schedule_pinned_at,
        value=row.date_value,
        set_at=row.date_set_at,
        note=row.date_note,
    )
    # New evidence, or none, takes the place of what an edit left on the amount,
    # which is still the person's.
    keep_set = amount_set(row, old_amount)
    for dimension in change.clear:
        clear(row, dimension)
        if dimension == "date" and date_chosen:
            row.date_value = tx.date
            row.date_set_at = tx.schedule_pinned_at
    if keep_set:
        row.amount_overridden = True
    elif change.amount and row.amount_state is None and row.amount_overridden is None:
        row.amount_overridden = False
    old_pin = tx.schedule_pinned_at
    if (change.amount and change.amount.value is not None) or (
        change.date and change.date.value is not None
    ):
        ledger.update_transaction(
            session,
            tx_id=tx.id,
            token=token,
            amount=change.amount.value if change.amount else None,
            date=new_date,
            account_ref=str(schedule.account_id),
            enter_due=False,
            refresh_schedule=False,
        )
        if new_date is None or not schedule.timing_varies:
            tx.schedule_pinned_at = old_pin
        # An explicit date on a varying schedule uses the same pin as a date edit.
    if change.amount and change.amount.value is not None and change.amount.value != old_amount:
        row.amount_overridden = True
    for dimension, evidence, value in (
        ("amount", change.amount, amount_of(tx, schedule)),
        ("date", change.date, tx.date),
    ):
        if evidence is not None:
            set_evidence(row, dimension, evidence, value, token)
    if schedule.timing_varies and (new_date is not None or date_chosen):
        tx.schedule_pinned_at = row.date_set_at
    session.flush()
    if (change.amount and change.amount.value is not None) or (
        change.date and change.date.value is not None
    ):
        schedules.touch_instance(session, tx, pin=False)
    after = describe(session, tx)
    audit.record(
        session,
        actor_token_id=token.id,
        action="schedule.certainty_update",
        entity_type="transaction",
        entity_id=tx.id,
        before=before,
        after=after,
    )
    if new_date is not None:
        due_entries.enter_edited_occurrence(session, tx, schedule, token)
    return after


def clone(session: Session, old: Transaction, new: Transaction) -> None:
    source = ensure(session, old)
    target = ensure(session, new, inherit=source)
    target.amount_overridden = source.amount_overridden
    for dimension in DIMENSIONS:
        _copy(source, target, dimension)
    session.flush()


# ---------------------------------------------------------------------------
# Projected slots (#518): evidence on a rule slot with no instance yet
# ---------------------------------------------------------------------------


def slot_holder(session: Session, schedule_id: uuid.UUID, slot: date) -> Transaction | None:
    """The transaction filling this slot, a live instance first; None = projected."""
    return session.scalar(
        select(Transaction)
        .where(Transaction.schedule_id == schedule_id, Transaction.occurrence_date == slot)
        .order_by(
            due_entries.open_clause().desc(),
            Transaction.superseded_by.is_(None).desc(),
            Transaction.created_at.desc(),
        )
        .limit(1)
    )


def slot_row(session: Session, schedule_id: uuid.UUID, slot: date) -> SlotCertainty | None:
    return session.scalar(
        select(SlotCertainty).where(
            SlotCertainty.schedule_id == schedule_id, SlotCertainty.occurrence_date == slot
        )
    )


def live_slots(session: Session, schedule_id: uuid.UUID) -> dict[date, SlotCertainty]:
    """Evidence still on unmaterialized slots of one schedule, by slot."""
    return {
        row.occurrence_date: row
        for row in session.scalars(
            select(SlotCertainty).where(
                SlotCertainty.schedule_id == schedule_id,
                SlotCertainty.materialized_into.is_(None),
            )
        )
    }


def _projection(session: Session, schedule: Schedule, slot: date) -> "tuple[date, PlannedAmount]":
    """The figure the forecast projects for this slot, refusing a slot the
    forecast cannot project."""
    from purser import schedule_amounts, schedules
    from purser.core import forecasting

    today = clock.ledger_today()
    if schedule.status != "active":
        raise LedgerError(f"only an active schedule projects slots (status is {schedule.status})")
    due = (
        schedule_timing.calendar_for(session, schedule).due(slot)
        if schedule.timing_varies
        else slot
    )
    if due < today:
        raise LedgerError(f"{due} is in the past; a past slot is never projected")
    if (due - today).days > schedules.FORECAST_MAX_DAYS:
        raise LedgerError(f"{slot} is beyond the {schedules.FORECAST_MAX_DAYS}-day forecast")
    if not forecasting.expand_rrule(schedule.rrule, dtstart=schedule.dtstart, start=slot, end=slot):
        raise LedgerError(f"{slot} is not a slot of this schedule's rule")
    figure = schedule_amounts.planned(session, schedule, [slot]).get(slot)
    if figure is None or figure.amount == 0:
        raise LedgerError("the rule estimates no amount yet, so the slot is not projected")
    return due, figure


def snapshot(session: Session, schedule: Schedule, due: date, amount: Decimal) -> dict[str, Any]:
    from purser import schedules

    actuals = schedules.matched_actuals(session, schedule)
    window = actuals[: _payments_read(schedule)] if schedule.amount_type == "estimated" else []
    return {
        "amount": str(amount),
        "date": due.isoformat(),
        "amount_basis": schedules.instance_basis(schedule, None, None),
        "date_basis": "estimated" if rule_states(schedule)[1] == "estimated" else "fixed",
        "window": {
            "count": len(window),
            "from": min(d for _, d in window).isoformat() if window else None,
            "to": max(d for _, d in window).isoformat() if window else None,
            "source": schedule.source,
            "as_of": clock.ledger_today().isoformat(),
        },
        "as_of": datetime.now(UTC).isoformat(),
        "backfilled": True,
    }


def slot_ref(schedule: Schedule, slot: date, tx: Transaction | None) -> dict[str, Any]:
    return {
        "schedule_id": str(schedule.id),
        "occurrence_date": slot.isoformat(),
        "transaction_id": str(tx.id) if tx is not None else None,
        "projected": tx is None,
    }


def describe_slot(
    session: Session, *, schedule_id: uuid.UUID, slot: date, history: bool = False
) -> dict[str, Any]:
    """One slot's certainty, materialized or not: a filled slot reads its
    transaction; a projected one its slot evidence over the rule's."""
    from purser import schedules

    schedule = schedules.get_schedule(session, schedule_id)
    tx = slot_holder(session, schedule.id, slot)
    if tx is not None:
        detail = describe(session, tx, history=history)
    else:
        due, figure = _projection(session, schedule, slot)
        row = live_slots(session, schedule.id).get(slot)
        detail = projected(
            schedule, slot, figure.amount, row, figure=figure, history=history, due=due
        )
    return {**detail, "slot": slot_ref(schedule, slot, tx)}


def update_slot(
    session: Session,
    *,
    schedule_id: uuid.UUID,
    slot: date,
    change: CertaintyUpdate,
    token: ApiToken,
) -> dict[str, Any]:
    """Set or clear evidence on one slot. A materialized slot is its
    instance's ``update``; a projected one keeps the rule's values (evidence
    only), never posts, and leaves every other slot alone."""
    from purser import schedules

    _validate(change, token)
    schedule = schedules.get_schedule(session, schedule_id, lock=True)
    tx = slot_holder(session, schedule.id, slot)
    if tx is None:
        lock_slots(session, schedule_id)
        # Materialization may have won while this write waited for the slot lock.
        session.refresh(schedule)
        tx = slot_holder(session, schedule.id, slot)
    if tx is not None:
        if not due_entries.is_plan(tx):
            raise LedgerError(
                f"slot {slot} is no longer planned (transaction {tx.id}); "
                "read it with its transaction_id"
            )
        for dimension, evidence, current in (
            ("amount", change.amount, amount_of(tx, schedule)),
            ("date", change.date, tx.date),
        ):
            if evidence is not None and evidence.value is not None and evidence.value != current:
                raise LedgerError(f"slot evidence cannot change {dimension}; omit value")
        # Even an identical supplied value must not enter the ledger edit path.
        change = change.model_copy(deep=True)
        for evidence in (change.amount, change.date):
            if evidence is not None:
                evidence.value = None
        result = update(session, tx_id=tx.id, change=change, token=token)
        return {**result, "slot": slot_ref(schedule, slot, tx)}
    due, figure = _projection(session, schedule, slot)
    amount = figure.amount
    for name, evidence, current in (("amount", change.amount, amount), ("date", change.date, due)):
        if evidence is not None and evidence.value is not None and evidence.value != current:
            raise LedgerError(
                f"a projected slot's {name} comes from the rule ({current}); omit value to "
                "keep it, change the rule with update_schedule, or set a different value "
                "once the slot materializes"
            )
    row = slot_row(session, schedule.id, slot)
    if row is not None:
        # An instance can disappear during account cleanup. Reactivate its slot
        # metadata without discarding the retained original or prior evidence.
        row.materialized_into = None
        row.materialized_at = None
    before = projected(schedule, slot, amount, row, figure=figure, due=due)
    if row is None:
        row = SlotCertainty(
            schedule_id=schedule.id,
            occurrence_date=slot,
            history=[],
            original=snapshot(session, schedule, due, amount),
        )
        session.add(row)
    row.history = [
        *(row.history or []),
        {
            "reason": "certainty_update",
            "at": datetime.now(UTC).isoformat(),
            "actor": str(token.id),
            "amount": before["amount"],
            "date": before["date"],
        },
    ]
    for dimension in change.clear:
        clear(row, dimension)
    if change.amount is not None:
        set_evidence(row, "amount", change.amount, amount, token)
    if change.date is not None:
        set_evidence(row, "date", change.date, due, token)
    session.flush()
    after = projected(schedule, slot, amount, row, figure=figure, due=due)
    audit.record(
        session,
        actor_token_id=token.id,
        action="schedule.slot_certainty_update",
        entity_type="schedule",
        entity_id=schedule.id,
        before={"occurrence_date": slot.isoformat(), **before},
        after={"occurrence_date": slot.isoformat(), **after},
    )
    return {**after, "slot": slot_ref(schedule, slot, None)}


class DimensionOut(BaseModel):
    state: Literal["estimated", "confirmed"]
    value: str | None
    source: str
    as_of: str | None = None
    note: str | None = None
    set_by: str | None = None
    set_at: str | None = None
    evidence_value: str | None = None
    value_overridden: bool | None = None


class OriginalOut(BaseModel):
    amount: str
    date: str
    amount_basis: str
    date_basis: str
    window: dict[str, Any] | None = None
    as_of: str
    backfilled: bool


class VarianceOut(BaseModel):
    amount: str
    days: int


class ActualOut(BaseModel):
    transaction_id: str
    match_id: str
    match_state: str
    status: str
    date: str
    amount: str | None
    variance: VarianceOut | None = None


class SlotOut(BaseModel):
    schedule_id: str
    occurrence_date: str
    transaction_id: str | None = Field(
        description="the instance filling the slot; null = projected"
    )
    projected: bool


class CertaintyOut(BaseModel):
    status: Literal["estimated", "confirmed", "pending_review", "matched", "matched_pending"]
    amount_estimated: bool
    date_estimated: bool
    amount_source: str | None = Field(
        default=None,
        description="Where the amount comes from, in words to show as they are "
        '("Average of the last 6 statements"); null when there is nothing to say.',
    )
    amount: DimensionOut
    date: DimensionOut
    original: OriginalOut | None = None
    actual: ActualOut | None = None
    history: list[dict[str, Any]] | None = None
    slot: SlotOut | None = Field(
        default=None,
        description="the rule slot: projected slots take evidence by schedule_id + occurrence_date",
    )


def projected(
    schedule: Schedule,
    slot: date,
    amount: Decimal,
    row: SlotCertainty | None = None,
    *,
    figure: "PlannedAmount | None",
    history: bool = False,
    due: date | None = None,
) -> dict[str, Any]:
    """A slot with no instance: the rule's states unless confirmed evidence
    still matches the projected leg (``amount``, the schedule account's). There
    is an original only after the first metadata write retains a snapshot."""
    amount_detail = _explicit(row, "amount", amount) or {
        "value": str(amount),
        "source": _basis(schedule),
        "as_of": clock.ledger_today().isoformat(),
    }
    due = due or slot
    date_detail = _explicit(row, "date", due) or {
        "value": due.isoformat(),
        "source": "recurrence_rule",
        "as_of": schedule.created_at.date().isoformat(),
    }
    estimated, source = amount_answer(schedule, amount, row, figure=figure)
    amount_detail["state"] = "estimated" if estimated else "confirmed"
    date_detail["state"] = "confirmed" if held(row, "date", due) else rule_states(schedule)[1]
    return {
        "status": certainty.status(amount_detail["state"], date_detail["state"]),
        "amount_estimated": estimated,
        "amount_source": source,
        "date_estimated": date_detail["state"] == "estimated",
        "amount": amount_detail,
        "date": date_detail,
        "original": row.original if row is not None else None,
        "actual": None,
        **({"history": row.history or []} if history and row is not None else {}),
    }


def perspective(detail: dict[str, Any], *, reverse: bool) -> dict[str, Any]:
    """Forecast provenance uses the same leg as its event, including variances."""
    if not reverse:
        return detail
    from copy import deepcopy

    out = deepcopy(detail)
    for obj, key in (
        (out["amount"], "value"),
        (out["amount"], "evidence_value"),
        (out.get("original"), "amount"),
        (out.get("actual"), "amount"),
        ((out.get("actual") or {}).get("variance"), "amount"),
    ):
        if obj is not None and obj.get(key) is not None:
            obj[key] = str(-Decimal(obj[key]))
    return out
