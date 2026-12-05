"""Split lines on a schedule (#1079 parts 2 and 3, decision 189; amends 118).

A schedule may carry **lines**, written as a split's lines are: a category or
an ``[Account]`` target, an amount in the flat form's sign, an optional memo.
The occurrence stays one flat expected row in the schedule's category, so the
forecast and budgets do not change. When an occurrence settles against a
**posted** bank row, the row is split into the lines through the split code a
person's split uses (``splits.split_by_schedule``, the one automatic split);
a pending bank row takes the schedule's category and is split when its
posted successor arrives (the confirmed match carries to it). A bank row a
person or an agent already categorized or split is left as it is.

**When the amount differs** (``schedules.on_difference``): ``line`` adds the
difference to one line (``difference_account_id`` names its target; NULL =
the largest line in the row's direction), ``category`` puts it on one extra
line to the category ``difference_account_id`` names, ``ask`` splits nothing
on its own: the row gets the ``split`` suggestion card with the schedule's
lines and the difference placed as ``line`` would place it. Lines that can no
longer be written (a target deleted, closed, of another currency), or a
destination account another writer holds at that instant, also give the card
instead. A difference applied on its own is recorded on the split's audit row
and on the line that took it.

Undoing the match takes the split away again (``give_back``): every merge
that settled one of its entries is undone first, then the row returns to the
category it had before, unless a person or an agent changed its lines since.
"""

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, object_session

from purser import audit
from purser import ledger as ledger_service
from purser.core import ledger as core
from purser.ledger import LedgerError
from purser.models import (
    Account,
    ApiToken,
    AuditLog,
    Schedule,
    ScheduleLine,
    Suggestion,
    Transaction,
)

if TYPE_CHECKING:
    from purser.models import Match
    from purser.splits import LineInput

RULES = ("line", "category", "ask")


@dataclass(frozen=True)
class Line:
    """A line resolved against its schedule's account."""

    account: Account
    amount: Decimal
    memo: str | None

    @property
    def target(self) -> str:
        return target_of(self.account)


def target_of(account: Account) -> str:
    """A line's target as a split writes it: a category path, or an
    ``[account path]``."""
    return str(account.path) if account.is_virtual else f"[{account.path}]"


# ---------------------------------------------------------------------------
# Writing a schedule's lines
# ---------------------------------------------------------------------------


def _target(session: Session, target: str, account: Account) -> Account:
    """The account a line names, checked as a split line is against the
    schedule's account: a category of its currency (no system account), or
    another open real account of its currency."""
    ref = core.parse_transfer_target(target)
    if ref is not None:
        other = ledger_service.resolve_account(session, ref)
        if other.is_virtual:
            raise LedgerError(f"{other.path} is a category; write it without brackets")
        if other.id == account.id:
            raise LedgerError(
                f"a line cannot be the schedule's own account ({account.path}); "
                "lines name a category or another account"
            )
        if other.closed_at is not None:
            raise LedgerError(f"{other.path} is closed; reopen it to book a line to it")
        if other.currency.strip() != account.currency.strip():
            raise LedgerError("currency mismatch (v1 has no FX)")
        return other
    category = ledger_service.resolve_account(session, target)
    if not category.is_virtual:
        raise LedgerError(
            f"{category.path} is a real account; write it as [{category.path}] for an account line"
        )
    ledger_service.refuse_system_account(category)
    ledger_service.check_category_currency(account.currency, category)
    return category


def resolve(session: Session, *, account: Account, lines: list["LineInput"]) -> list[Line]:
    """The lines sent for a schedule on ``account``: two to 50, none zero,
    no backing rows (a schedule's ``[Account]`` line becomes a split entry
    when it is applied, settled there as any split entry is)."""
    from purser import splits

    if not lines:
        return []
    if len(lines) < 2:
        raise LedgerError("a schedule's lines are two or more; send [] to clear them")
    splits.check_limits(lines)
    out = []
    for i, line in enumerate(lines, start=1):
        if line.backing_ids:
            raise LedgerError(f"line {i}: a schedule's line names no backing rows")
        amount = core.quantize(line.amount)
        if amount == 0:
            raise LedgerError(f"line {i}: an amount of zero is no line")
        memo = line.memo.strip() if line.memo and line.memo.strip() else None
        out.append(Line(_target(session, line.target, account), amount, memo))
    return out


def from_transaction(session: Session, *, account: Account, tx_id: uuid.UUID) -> list[Line]:
    """The current lines of split ``tx_id`` (its correction chain's live row)
    on the schedule's account: "use this transaction's lines"."""
    from purser import lineage, splits

    head = session.get(Transaction, lineage.current_rows(session, [tx_id])[tx_id])
    if head is None or head.split_account_id is None:
        raise LedgerError(f"transaction {tx_id} is not a split; lines_from names a split")
    if head.split_account_id != account.id:
        raise LedgerError(f"transaction {tx_id} is a split on another account than the schedule's")
    return [
        Line(_target(session, str(line["target"]), account), line["amount"], line["memo"])
        for line in splits.describe_lines(session, head)
    ]


def requested(
    session: Session,
    *,
    account: Account,
    lines: list["LineInput"] | None,
    lines_from: uuid.UUID | None,
) -> list[Line] | None:
    """The lines a create or an update sends: ``lines`` ([] clears them) or
    ``lines_from`` (a split transaction's lines), never both; None keeps the
    schedule's."""
    if lines is not None and lines_from is not None:
        raise LedgerError("send lines or lines_from, not both")
    if lines_from is not None:
        return from_transaction(session, account=account, tx_id=lines_from)
    if lines is not None:
        return resolve(session, account=account, lines=lines)
    return None


def amount_for(
    lines: list[Line] | None, amount_type: str, amount: Decimal | None
) -> Decimal | None:
    """A fixed-amount schedule sent lines without an amount expects their
    sum; an estimated one keeps its estimate, and an amount sent stays."""
    if lines and amount is None and amount_type == "fixed":
        return total(lines)
    return amount


def total(lines: list[Line]) -> Decimal:
    return sum((line.amount for line in lines), Decimal(0))


def _shape(schedule: Schedule) -> dict[str, Any]:
    return {
        "lines": [
            {
                "category": target_of(line.account) if line.account is not None else None,
                "amount": str(line.amount),
                "memo": line.memo,
            }
            for line in schedule.lines
        ],
        "on_difference": schedule.on_difference,
        "difference_target": _difference_target(schedule),
    }


def _difference_target(schedule: Schedule) -> str | None:
    if schedule.difference_account_id is None:
        return None
    session = object_session(schedule)
    account = session.get(Account, schedule.difference_account_id) if session else None
    return target_of(account) if account is not None else None


def store(
    session: Session,
    schedule: Schedule,
    *,
    lines: list[Line] | None,
    on_difference: str | None,
    difference_target: str | None,
    difference_sent: bool,
    token: ApiToken | None,
) -> None:
    """Write the schedule's lines (``lines``: None keeps them, [] clears
    them) and its difference rule (``on_difference`` None keeps it;
    ``difference_target`` changes only when ``difference_sent``), audited
    ``schedule.lines``. A transfer schedule takes no lines. ``line`` names
    one of the lines' targets (when the lines change and the named target is
    no longer among them, the largest line takes it again); ``category``
    needs a category; ``ask`` takes none."""
    if lines is None and on_difference is None and not difference_sent:
        return
    if lines and schedule.counterparty_account_id is not None:
        raise LedgerError("a transfer schedule takes no lines; its instances are the transfer")
    if on_difference is not None and on_difference not in RULES:
        raise LedgerError("on_difference must be line | category | ask")
    account = session.get(Account, schedule.account_id)
    assert account is not None
    before = _shape(schedule)
    if lines is not None:
        schedule.lines.clear()
        session.flush()
        for position, line in enumerate(lines):
            schedule.lines.append(
                ScheduleLine(
                    position=position,
                    account_id=line.account.id,
                    account=line.account,
                    amount=line.amount,
                    memo=line.memo,
                )
            )
    rule = on_difference if on_difference is not None else schedule.on_difference
    if rule != schedule.on_difference:
        schedule.on_difference = rule
        if not difference_sent:
            schedule.difference_account_id = None
    line_accounts = {line.account_id for line in schedule.lines}
    if difference_sent:
        if difference_target is None:
            schedule.difference_account_id = None
        elif rule == "ask":
            raise LedgerError("on_difference=ask splits nothing on its own; it takes no target")
        elif rule == "line":
            target = _target(session, difference_target, account)
            if target.id not in line_accounts:
                raise LedgerError(
                    f"difference_target {difference_target} is none of the schedule's lines"
                )
            schedule.difference_account_id = target.id
        else:
            target = _target(session, difference_target, account)
            if not target.is_virtual:
                raise LedgerError("on_difference=category puts the difference on a category")
            schedule.difference_account_id = target.id
    elif (
        rule == "line"
        and schedule.difference_account_id is not None
        and schedule.difference_account_id not in line_accounts
    ):
        schedule.difference_account_id = None
    if rule == "category" and schedule.difference_account_id is None:
        raise LedgerError("on_difference=category needs difference_target, a category path")
    session.flush()
    after = _shape(schedule)
    if after != before:
        audit.record(
            session,
            actor_token_id=token.id if token is not None else None,
            action="schedule.lines",
            entity_type="schedule",
            entity_id=schedule.id,
            before=before,
            after=after,
        )


def describe(schedule: Schedule) -> dict[str, Any]:
    """What REST and MCP read back: ``lines`` ({category, amount, memo};
    category null once its target was deleted), ``on_difference`` and
    ``difference_target``."""
    return {
        "lines": [
            {
                "category": target_of(line.account) if line.account is not None else None,
                "amount": core.quantize(line.amount),
                "memo": line.memo,
            }
            for line in schedule.lines
        ],
        "on_difference": schedule.on_difference,
        "difference_target": _difference_target(schedule),
    }


# ---------------------------------------------------------------------------
# Applying them when an occurrence settles
# ---------------------------------------------------------------------------


@dataclass
class Placement:
    """The lines to write for a bank amount: ``lines`` (target, amount,
    memo), the ``difference`` from the schedule's lines, the index of the
    line that took it (None: no line, or none left), and whether the row is
    to be asked about instead (``ask``)."""

    lines: list[tuple[str, Decimal, str | None]]
    difference: Decimal
    took: int | None
    ask: bool


def place(
    session: Session,
    *,
    lines: list[ScheduleLine],
    rule: str,
    difference_account_id: uuid.UUID | None,
    amount: Decimal,
    currency: str,
    own_account_id: uuid.UUID,
) -> Placement:
    """Where a schedule's ``lines`` and the bank ``amount``'s difference go
    under ``rule``. A line that can no longer be written (its target
    deleted, closed, of another currency, or the row's own account) is left
    out and the row is asked about."""
    usable: list[tuple[ScheduleLine, Account]] = []
    broken = False
    for line in lines:
        account = line.account
        if (
            account is None
            or account.closed_at is not None
            or account.currency.strip() != currency.strip()
            or account.id == own_account_id
        ):
            broken = True
            continue
        usable.append((line, account))
    out = [(target_of(a), core.quantize(line.amount), line.memo) for line, a in usable]
    difference = core.quantize(amount) - sum((value for _, value, _ in out), Decimal(0))
    took: int | None = None
    ask = broken or (rule == "ask" and difference != 0)
    if difference != 0 and rule == "category":
        category = session.get(Account, difference_account_id) if difference_account_id else None
        if category is None or category.currency.strip() != currency.strip():
            ask = True
        else:
            out.append((target_of(category), difference, None))
            took = len(out) - 1
    elif difference != 0 and out:
        named = next(
            (i for i, (line, _) in enumerate(usable) if line.account_id == difference_account_id),
            None,
        )
        if named is None:
            same = [i for i, (_, value, _) in enumerate(out) if (value > 0) == (amount > 0)]
            pool = same or list(range(len(out)))
            named = max(pool, key=lambda i: abs(out[i][1]))
        target, value, memo = out[named]
        value += difference
        if value == 0:
            del out[named]
        else:
            out[named] = (target, value, memo)
            took = named
    elif difference != 0:
        ask = True
    if len(out) < 2:
        ask = True
    return Placement(lines=out, difference=difference, took=took, ask=ask)


def _destinations_free(
    session: Session, lines: list[tuple[str, Decimal, str | None]], own_account_id: uuid.UUID
) -> bool:
    """Lock the row's own account and the accounts the ``[Account]`` lines
    book to without waiting (the split's LOCK ORDER takes them before the
    row, and the matcher holds the row already): False when another writer
    holds one."""
    ids = {own_account_id}
    for target, _, _ in lines:
        ref = core.parse_transfer_target(target)
        if ref is not None:
            ids.add(ledger_service.resolve_account(session, ref).id)
    got = session.execute(
        select(Account.id)
        .where(Account.id.in_(ids))
        .with_for_update(key_share=True, skip_locked=True)
    ).all()
    return len(got) == len(ids)


def settle(
    session: Session,
    *,
    entry: Transaction,
    bank_row: Transaction,
    match: "Match",
    token: ApiToken | None,
    provenance: dict[str, Any],
) -> Transaction | None:
    """Apply the schedule's lines to the posted ``bank_row`` the occurrence
    ``entry`` settled (the caller checked that the row is flat and not a
    person's). Returns the split's row, or None when the row is to be asked
    about instead: the split card is then created (or an open one for the
    row takes these lines), and the caller gives the row the schedule's
    category as for a schedule without lines."""
    from purser import lineage, splits

    schedule = session.get(Schedule, entry.schedule_id) if entry.schedule_id else None
    if schedule is None or not schedule.lines or bank_row.status != "posted":
        return None
    own = splits.own_leg(bank_row)
    assert own is not None  # the caller read a flat row
    amount = core.quantize(Decimal(own.amount))
    placement = place(
        session,
        lines=list(schedule.lines),
        rule=schedule.on_difference,
        difference_account_id=schedule.difference_account_id,
        amount=amount,
        currency=own.currency,
        own_account_id=own.account_id,
    )
    if not placement.ask and not _destinations_free(session, placement.lines, own.account_id):
        placement.ask = True
    if placement.ask:
        _ask(session, schedule=schedule, bank_row=bank_row, own_account=own.account, amount=amount)
        return None
    line_extra: dict[int, dict[str, Any]] = {}
    extra = {**provenance, "lines_total": str(total_of(schedule))}
    if placement.took is not None:
        line_extra[placement.took] = {"difference": str(placement.difference)}
        extra["difference"] = str(placement.difference)
        extra["difference_target"] = placement.lines[placement.took][0]
    try:
        result = splits.split_by_schedule(
            session,
            tx_id=bank_row.id,
            lines=[
                splits.LineInput(target=target, amount=value, memo=memo)
                for target, value, memo in placement.lines
            ],
            match=match,
            token=token,
            audit_extra=extra,
            line_extra=line_extra,
        )
    except LedgerError:
        # What the split code refuses here (a row that moved on) is asked.
        _ask(session, schedule=schedule, bank_row=bank_row, own_account=own.account, amount=amount)
        return None
    head_id = uuid.UUID(result["transaction_id"])
    return session.get(Transaction, lineage.current_rows(session, [head_id])[head_id])


def total_of(schedule: Schedule) -> Decimal:
    return core.quantize(sum((line.amount for line in schedule.lines), Decimal(0)))


def _ask(
    session: Session,
    *,
    schedule: Schedule,
    bank_row: Transaction,
    own_account: Account,
    amount: Decimal,
) -> None:
    """The ``split`` card for the row, with the schedule's lines and the
    difference placed as the ``line`` rule places it. An open card for the
    row (a "split like last time?") takes these lines instead; a card a
    person decided stays decided."""
    from purser import lineage
    from purser import suggestions as suggestions_service

    placement = place(
        session,
        lines=list(schedule.lines),
        rule="line",
        difference_account_id=(
            schedule.difference_account_id if schedule.on_difference == "line" else None
        ),
        amount=amount,
        currency=own_account.currency,
        own_account_id=own_account.id,
    )
    if not placement.lines:
        return
    root = lineage.correction_roots(session, [bank_row.id])[bank_row.id]
    draft = suggestions_service.SplitDraft.model_validate(
        {
            "transaction_id": str(bank_row.id),
            "schedule_id": str(schedule.id),
            "schedule": schedule.name,
            "account": str(own_account.path),
            "date": bank_row.date.isoformat(),
            "amount": str(amount),
            "difference": str(placement.difference),
            "payee": bank_row.payee.name if bank_row.payee else None,
            "lines": [
                {"target": target, "amount": str(value), "memo": memo, "backing_ids": []}
                for target, value, memo in placement.lines
            ],
        }
    )
    fingerprint = suggestions_service.split_fingerprint(root)
    card, created = suggestions_service._create_once(
        session,
        kind=suggestions_service.KIND_SPLIT,
        draft=draft.stored(),
        source=suggestions_service.SOURCE_DETECTED,
        fingerprint=fingerprint,
        subject_account_id=own_account.id,
        subject_payee_id=bank_row.payee_id,
        counterparty_account_id=None,
        evidence=None,
        confidence=None,
        detector=suggestions_service.SPLIT_DETECTOR,
        detector_version=1,
        actor_token_id=None,
        event_payload={"transaction_id": str(bank_row.id), "template_id": None},
    )
    if not created and card.status == suggestions_service.STATUS_OPEN:
        card.draft = draft.stored()
        session.flush()


# ---------------------------------------------------------------------------
# Undoing the match
# ---------------------------------------------------------------------------


def _latest_lines_change(session: Session, head: Transaction) -> AuditLog | None:
    """The latest write of the row's lines along its correction chain: a
    split or an un-split, by anyone."""
    from purser import lineage

    chain = [head.id, *lineage.correction_ancestry(session, [head.id])[head.id]]
    return session.execute(
        select(AuditLog)
        .where(
            AuditLog.action.in_(("transaction.split", "transaction.unsplit")),
            or_(
                AuditLog.entity_id.in_(chain),
                and_(AuditLog.replacement_id.is_not(None), AuditLog.replacement_id.in_(chain)),
            ),
        )
        .order_by(*audit.latest_first())
        .limit(1)
    ).scalar_one_or_none()


def split_by(session: Session, head: Transaction, match: "Match") -> dict[str, Any] | None:
    """The audit payload of the schedule split ``match`` wrote on ``head``,
    when it is still the latest change of the row's lines; else None."""
    if head.split_account_id is None:
        return None
    latest = _latest_lines_change(session, head)
    if latest is None or latest.action != "transaction.split":
        return None
    after = (latest.before_after or {}).get("after") or {}
    if after.get("source") != "schedule" or after.get("match_id") != str(match.id):
        return None
    return dict(after)


def give_back(
    session: Session, *, head: Transaction, match: "Match", actor_token_id: uuid.UUID | None
) -> Transaction | None:
    """Undo of ``match``: when its schedule split is still the row's latest
    lines, release every merge that settled one of the split's entries (the
    other account's bank row is unmatched again and gets its category back),
    then remove the split, back to the category the row had before, recorded
    as automation's (its source then, else ``match_undone``). Lines a person
    or an agent wrote since stay. Returns the row, or None when nothing was
    given back."""
    from purser import hand_entries, lineage, merges, split_backing, splits

    given = split_by(session, head, match)
    if given is None or "previous_category_id" not in given:
        return None
    previous = session.get(Account, uuid.UUID(given["previous_category_id"]))
    if previous is None:
        return None
    token = session.get(ApiToken, actor_token_id) if actor_token_id is not None else None
    root = lineage.correction_roots(session, [head.id])[head.id]
    for merge_id in {m.id for _, m in merges.live_entries(session, [root]).get(root, [])}:
        # Mechanical, not a person rejecting the pair: settling again may
        # attach the same row on its own.
        merges.unmerge(
            session, merge_id=merge_id, token=token, reason="match.unmatch", remember=False
        )
        split_backing.forget_unmerge(
            session, merges.get_merge(session, merge_id), token=token, reason="match.unmatch"
        )
    head_id = lineage.current_rows(session, [head.id])[head.id]
    result = splits.unsplit_transaction(
        session,
        tx_id=head_id,
        token=token,
        category_ref=str(previous.id),
        origin=core.Origin.RULE,
    )
    row = session.get(Transaction, uuid.UUID(result["transaction_id"]))
    assert row is not None
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="transaction.categorize",
        entity_type="transaction",
        entity_id=row.id,
        before={"category": str(previous.path)},
        after={
            "category": str(previous.path),
            "provenance_only": True,
            "source": given.get("previous_source") or hand_entries.SOURCE_MATCH_UNDONE,
            "restored": True,
            "match_id": str(match.id),
            "reason": "the match that split this row by its schedule was undone",
        },
    )
    return row


def withdraw_card(
    session: Session, *, head: Transaction, match: "Match", actor_token_id: uuid.UUID | None
) -> None:
    """Undo of ``match``: the open split card its schedule gave the row
    (``ask``) goes with it, since the row no longer settles an occurrence."""
    from purser import lineage
    from purser import suggestions as suggestions_service

    expected = session.get(Transaction, match.expected_id)
    if expected is None or expected.schedule_id is None:
        return
    root = lineage.correction_roots(session, [head.id])[head.id]
    card = session.execute(
        select(Suggestion).where(
            Suggestion.fingerprint == suggestions_service.split_fingerprint(root),
            Suggestion.status == suggestions_service.STATUS_OPEN,
        )
    ).scalar_one_or_none()
    if card is None or (card.draft or {}).get("schedule_id") != str(expected.schedule_id):
        return
    suggestions_service._close_card(
        session,
        card,
        status=suggestions_service.STATUS_WITHDRAWN,
        actor_token_id=actor_token_id,
        reason="match_undone",
    )


def lock_for_release(session: Session, match: "Match") -> None:
    """The locks an undo of ``match`` takes before the match row, in the
    LOCK ORDER: the accounts a schedule split of the bank row books to
    (taking the split away may undo merges there), then the bank line."""
    from purser import lineage, matching, splits

    head_id = lineage.current_rows(session, [match.posted_id])[match.posted_id]
    head = session.get(Transaction, head_id)
    if head is not None and head.split_account_id is not None:
        splits._lock_destinations(session, head, [])
    matching.lock_bank_line(session, match.posted_id)
