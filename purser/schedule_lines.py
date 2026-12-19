"""Split lines on a schedule (#1079 parts 2 and 3, decision 189; amends 118).

A schedule may carry **lines**, written as a split's lines are: a category or
an ``[Account]`` target, an amount in the flat form's sign, an optional memo.
The occurrence uses the schedule's own category before settlement. A due
single-account occurrence with category lines counts as pending. When it settles against a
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
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session, object_session

from purser import audit, hand_entries
from purser import ledger as ledger_service
from purser.core import ledger as core
from purser.ledger import LedgerError
from purser.models import (
    Account,
    ApiToken,
    AuditLog,
    LoanTerms,
    Payee,
    Posting,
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
    takes_difference: bool = False
    settled: bool = False
    from_loan_terms: bool = False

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
    if sum(line.takes_difference for line in lines) > 1:
        raise LedgerError("choose one category line to take the difference")
    for i, line in enumerate(lines, start=1):
        if line.backing_ids:
            raise LedgerError(f"line {i}: a schedule's line names no backing rows")
        amount = core.quantize(line.amount)
        if amount == 0:
            raise LedgerError(f"line {i}: an amount of zero is no line")
        memo = line.memo.strip() if line.memo and line.memo.strip() else None
        target = _target(session, line.target, account)
        if line.takes_difference and not target.is_virtual:
            raise LedgerError("only a category line takes the difference")
        out.append(
            Line(target, amount, memo, line.takes_difference, from_loan_terms=line.from_loan_terms)
        )
    marked = [line for line in out if line.from_loan_terms]
    if marked:
        principal = next((line for line in marked if line.account.type == "loan"), None)
        interest = next((line for line in marked if line.account.is_virtual), None)
        terms = session.get(LoanTerms, principal.account.id) if principal is not None else None
        if (
            len(marked) != 2
            or terms is None
            or interest is None
            or terms.interest_category_id != interest.account.id
            or total(marked) >= 0
        ):
            raise LedgerError(
                "mark one loan with terms and its interest category, with a combined amount out"
            )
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
        Line(
            _target(session, str(line["target"]), account),
            line["amount"],
            line["memo"],
            line["takes_difference"],
            line.get("merge_kind") == "feed_rows",
        )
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
                "takes_difference": line.takes_difference,
                "from_loan_terms": line.from_loan_terms,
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
                    takes_difference=line.takes_difference,
                    from_loan_terms=line.from_loan_terms,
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
            if not target.is_virtual:
                raise LedgerError("only a category line takes the difference")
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
                "takes_difference": line.takes_difference,
                "from_loan_terms": line.from_loan_terms,
            }
            for line in schedule.lines
        ],
        "on_difference": schedule.on_difference,
        "difference_target": _difference_target(schedule),
    }


def capture_amounts(session: Session, schedule: Schedule, entry: Transaction) -> dict[int, Decimal]:
    """Overrides of the pair's amounts for this occurrence's line snapshot."""
    from purser import loans
    from purser.core import forecasting
    from purser.core import loans as core_loans

    marked = [(i, line) for i, line in enumerate(schedule.lines) if line.from_loan_terms]
    principal = next(
        ((i, line) for i, line in marked if line.account and line.account.type == "loan"), None
    )
    interest = next(
        ((i, line) for i, line in marked if line.account and line.account.is_virtual), None
    )
    if principal is None or interest is None or principal[1].account_id is None:
        return {}
    inputs = loans.capture_inputs(session, principal[1].account_id, on=entry.date)
    if inputs is None or inputs[0].interest_category_id != interest[1].account_id:
        return {}
    data, owed = inputs
    on = entry.date
    previous = (
        forecasting.previous_due(
            schedule.rrule, dtstart=schedule.dtstart, day=on, excluding=entry.occurrence_date
        )
        if data.terms.interest_method == "daily_simple"
        else None
    )
    if previous is None:
        contractual = core_loans.due_dates(
            data.terms, start=data.terms.first_payment_on, through=on - timedelta(days=1)
        )
        previous = contractual[-1] if contractual else data.terms.started_on
    charge = core_loans.interest_for_payment(
        data.terms, data.rates, balance_owed=owed, previous_on=previous, payment_on=on
    )
    return {
        principal[0]: principal[1].amount + interest[1].amount + charge,
        interest[0]: -charge,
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
    marked: int | None = None


def place(
    session: Session,
    *,
    lines: Sequence[ScheduleLine | Line],
    rule: str,
    difference_account_id: uuid.UUID | None,
    amount: Decimal,
    currency: str,
    own_account_id: uuid.UUID,
    explicit: bool = False,
    remainder: Account | None = None,
) -> Placement:
    """Where a schedule's ``lines`` and the bank ``amount``'s difference go
    under ``rule``. A line that can no longer be written (its target
    deleted, closed, of another currency, or the row's own account) is left
    out and the row is asked about.

    ``remainder`` (decision 308): a difference the rule does not place on a
    category line (``ask``, a ``category`` target that cannot be used, or no
    category line at all) goes on one added line to this category instead of
    asking, so account lines keep their amounts and nothing waits for a card."""
    usable: list[tuple[ScheduleLine | Line, Account]] = []
    broken = False
    calculated_zero = any(line.amount == 0 for line in lines)
    for line in lines:
        account = line.account
        if line.amount == 0 and account is not None and not account.is_virtual:
            continue
        if account is None or not _writable(line, account, currency, own_account_id):
            broken = True
            continue
        usable.append((line, account))
    out = [(target_of(a), core.quantize(line.amount), line.memo) for line, a in usable]
    difference = core.quantize(amount) - sum((value for _, value, _ in out), Decimal(0))
    took: int | None = None
    categories = [i for i, (_, account) in enumerate(usable) if account.is_virtual]
    marked = next((i for i in categories if usable[i][0].takes_difference), None)
    ask = broken or (difference != 0 and (rule == "ask" or not categories))
    category = (
        session.get(Account, difference_account_id)
        if difference != 0 and rule == "category" and difference_account_id
        else None
    )
    unusable = category is None or category.currency.strip() != currency.strip()
    if (
        remainder is not None
        and difference != 0
        and (
            rule == "ask"
            or (rule == "category" and unusable)
            or (rule != "category" and not categories)
        )
    ):
        out.append((target_of(remainder), difference, None))
        took = len(out) - 1
        ask = broken
    elif difference != 0 and rule == "category" and (categories or remainder is not None):
        ask = broken
        if category is None or unusable:
            ask = True
        else:
            out.append((target_of(category), difference, None))
            took = len(out) - 1
    elif difference != 0 and categories:
        named = marked
        if named is None:
            named = next(
                (i for i in categories if usable[i][1].id == difference_account_id),
                None,
            )
        if named is None:
            same = [i for i in categories if (out[i][1] > 0) == (amount > 0)]
            named = max(same or categories, key=lambda i: abs(out[i][1]))
        target, value, memo = out[named]
        out[named] = (target, value + difference, memo)
        took = named
    kept = [i for i, (_, value, _) in enumerate(out) if value != 0]
    out = [out[i] for i in kept]
    if not out or (len(out) < 2 and not (explicit or calculated_zero)):
        ask = True
    return Placement(
        lines=out,
        difference=difference,
        took=kept.index(took) if took is not None and took in kept else None,
        ask=ask,
        marked=kept.index(marked) if marked is not None and marked in kept else None,
    )


def _writable(
    line: ScheduleLine | Line, account: Account, currency: str, own_account_id: uuid.UUID
) -> bool:
    """Whether ``line`` can still be written on a row of ``currency`` on
    ``own_account_id``: its account open (or already settled), of that
    currency, and not the row's own account."""
    return (
        (account.closed_at is None or (isinstance(line, Line) and line.settled))
        and account.currency.strip() == currency.strip()
        and account.id != own_account_id
    )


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


def entry_lines(session: Session, entry: Transaction) -> list[Line]:
    """The logical lines of a split, including any leg now held in clearing."""
    from purser import splits

    return [
        Line(
            ledger_service.resolve_account(session, str(line["target"]).strip("[]")),
            line["amount"],
            line["memo"],
            line["takes_difference"],
            line.get("merge_kind") == "feed_rows",
        )
        for line in splits.describe_lines(session, entry)
    ]


def _template_lines(session: Session, terms: dict[str, Any]) -> list[ScheduleLine]:
    return [
        ScheduleLine(
            account=session.get(Account, uuid.UUID(line["account_id"]))
            if line["account_id"]
            else None,
            amount=Decimal(line["amount"]),
            memo=line["memo"],
            takes_difference=line["takes_difference"],
            from_loan_terms=line.get("from_loan_terms", False),
        )
        for line in terms["lines"]
    ]


def _difference_settings(
    entry: Transaction | None, schedule: Schedule | None
) -> tuple[str, uuid.UUID | None]:
    if entry is not None and entry.entry_terms is not None:
        terms = entry.entry_terms
        target = terms["difference_account_id"]
        return str(terms["on_difference"]), uuid.UUID(target) if target else None
    return (schedule.on_difference, schedule.difference_account_id) if schedule else ("line", None)


def _remainder_category(
    session: Session,
    entry: Transaction,
    amount: Decimal,
    rule: str,
    difference_account_id: uuid.UUID | None,
) -> Account:
    """Where a split entry's difference goes when the split itself cannot
    take it (decision 308): no category line is written, the rule is ``ask``,
    or a ``category`` target cannot be used. Under ``line`` and ``category``
    an entered occurrence's captured template still decides, as ``line``
    would place it among the template's category lines (a line dropped at
    entry because it was zero included): the marked line, else the named
    one, else the largest in the row's direction. Otherwise, and for a
    manual split, the uncategorized placeholder of the row's direction,
    which the review predicate flags on a bank row."""
    from purser.feed.importer import _uncategorized

    if rule != "ask" and entry.entry_terms is not None:
        categories = [
            line
            for line in _template_lines(session, entry.entry_terms)
            if line.account is not None and line.account.is_virtual
        ]
        chosen = next((line for line in categories if line.takes_difference), None) or next(
            (
                line
                for line in categories
                if line.account and line.account.id == difference_account_id
            ),
            None,
        )
        if chosen is None and categories:
            same = [line for line in categories if (line.amount > 0) == (amount > 0)]
            chosen = max(same or categories, key=lambda line: abs(line.amount))
        if chosen is not None and chosen.account is not None:
            return chosen.account
    return _uncategorized(session, income=amount > 0)


def entry_split(session: Session, *, tx: Transaction, token: ApiToken | None) -> Transaction | None:
    """Write an entered occurrence's captured lines as its split (decision
    308): the occurrence's own leg keeps its amount, account lines become
    split entries on their accounts, a difference from the lines' total goes
    where the schedule's rule says, and when the rule would ask, on one added
    line to the occurrence's category. A line that can no longer be written
    (its account closed since) is left out and its amount goes on one added
    line on the uncategorized placeholder, which flags the bank row once it
    settles. No line left: the row stays flat. The caller holds the line
    accounts, the schedule and the row, in that order."""
    from purser import splits

    terms = tx.entry_terms
    legs = hand_entries.flat_category(tx)
    if not terms or not terms.get("lines") or legs is None:
        return None
    real, category = legs
    amount = core.quantize(Decimal(real.amount))
    rule, difference_target_id = _difference_settings(tx, None)
    template = _template_lines(session, terms)
    writable = [
        line
        for line in template
        if line.account is not None
        and _writable(line, line.account, real.currency, real.account_id)
    ]
    dropped = core.quantize(
        sum((line.amount for line in template if line not in writable), Decimal(0))
    )
    placement = place(
        session,
        lines=writable,
        rule=rule,
        difference_account_id=difference_target_id,
        amount=amount - dropped,
        currency=real.currency,
        own_account_id=real.account_id,
        remainder=category.account,
    )
    if dropped != 0:
        from purser.feed.importer import _uncategorized

        placement.lines.append(
            (target_of(_uncategorized(session, income=amount > 0)), dropped, None)
        )
    if not placement.lines or sum(value for _, value, _ in placement.lines) != amount:
        return None
    if len(placement.lines) == 1:
        # One line left (a loan's zero interest or zero principal, decision
        # 301): an account line is a one-line split, a category line is the
        # flat row's category.
        target, _, _ = placement.lines[0]
        if core.parse_transfer_target(target) is None:
            return _recategorize_entry(session, tx, category, target, token)
    line_extra: dict[int, dict[str, Any]] = {}
    extra: dict[str, Any] = {
        "source": hand_entries.SOURCE_SCHEDULE,
        "schedule_id": str(tx.schedule_id),
        "occurrence_id": str(tx.id),
        "reason": "entered with its schedule's lines",
        "lines_total": str(sum((line.amount for line in template), Decimal(0))),
    }
    if placement.took is not None:
        line_extra[placement.took] = {"difference": str(placement.difference)}
        extra["difference"] = str(placement.difference)
        extra["difference_target"] = placement.lines[placement.took][0]
    splits.apply_replacement(
        session,
        tx_id=tx.id,
        lines=[
            splits.LineInput(
                target=target, amount=value, memo=memo, takes_difference=i == placement.marked
            )
            for i, (target, value, memo) in enumerate(placement.lines)
        ],
        token=token,
        audit_extra=extra,
        line_extra=line_extra,
    )
    return tx


def _recategorize_entry(
    session: Session, tx: Transaction, leg: Posting, target: str, token: ApiToken | None
) -> Transaction:
    """An entered occurrence whose one line left is a category: the pending
    row books to it, in place."""
    account = ledger_service.resolve_account(session, target)
    if leg.account_id == account.id:
        return tx
    before = str(leg.account.path)
    leg.account = account  # relationship, not FK (expire_on_commit=False)
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id if token is not None else None,
        action="transaction.categorize",
        entity_type="transaction",
        entity_id=tx.id,
        before={"category": before},
        after={
            "category": str(account.path),
            "source": hand_entries.SOURCE_SCHEDULE,
            "schedule_id": str(tx.schedule_id),
            "occurrence_id": str(tx.id),
            "reason": "entered with its schedule's lines",
        },
    )
    return tx


def settle(
    session: Session,
    *,
    entry: Transaction,
    bank_row: Transaction,
    token: ApiToken | None,
    provenance: dict[str, Any],
    payee: str | None = None,
) -> Transaction | Account | None:
    """Apply the matched entry's lines to the bank row.

    An entry that is already a split (an entered occurrence, decision 308,
    or a manual split, decision 248) keeps its account lines as written: a
    difference goes where the rule says, and when the rule would ask it goes
    on one added line (``_remainder_category``). A planned occurrence's
    template splits the bank row, pending or posted, and can ask.
    """
    from purser import lineage, merges, splits

    schedule = (
        session.get(Schedule, entry.schedule_id)
        if entry.schedule_id and entry.entry_terms is None
        else None
    )
    explicit = entry_lines(session, entry)
    template = schedule.lines if schedule is not None else []
    source_lines: Sequence[ScheduleLine | Line] = explicit or template
    if not source_lines:
        return None
    own = splits.own_leg(bank_row)
    assert own is not None  # the caller read a flat row
    amount = core.quantize(Decimal(own.amount))
    rule, difference_target_id = _difference_settings(entry, schedule)
    placement = place(
        session,
        lines=source_lines,
        rule=rule,
        difference_account_id=difference_target_id,
        amount=amount,
        currency=own.currency,
        own_account_id=own.account_id,
        explicit=bool(explicit),
        remainder=(
            _remainder_category(session, entry, amount, rule, difference_target_id)
            if explicit
            else None
        ),
    )
    if len(placement.lines) == 1 and not placement.ask and (not explicit or rule == "line"):
        target = placement.lines[0][0]
        if core.parse_transfer_target(target) is None:
            return ledger_service.resolve_account(session, target)
    if not explicit and not placement.ask:
        placement.ask = not _destinations_free(session, placement.lines, own.account_id)
    if placement.ask:
        _ask(
            session,
            schedule=schedule,
            bank_row=bank_row,
            own_account=own.account,
            amount=amount,
            lines=source_lines,
            entry=entry,
        )
        return None
    line_extra: dict[int, dict[str, Any]] = {}
    extra = {**provenance, "lines_total": str(sum(line.amount for line in source_lines))}
    if explicit and "source_held" not in extra:
        extra["source_held"] = [
            {"account_id": str(line.account.id), "amount": str(line.amount), "memo": line.memo}
            for line in explicit
            if line.settled
        ]
    if placement.took is not None:
        line_extra[placement.took] = {"difference": str(placement.difference)}
        extra["difference"] = str(placement.difference)
        extra["difference_target"] = placement.lines[placement.took][0]
    settled = [(line.target, line.amount, line.memo) for line in explicit if line.settled]
    requested = []
    for i, (target, value, memo) in enumerate(placement.lines):
        key = (target, value, memo)
        held = key in settled
        if held:
            settled.remove(key)
        requested.append(
            splits.LineInput(
                target=target,
                amount=value,
                memo=memo,
                takes_difference=i == placement.marked,
                settled=held,
            )
        )
    try:
        result = splits.apply_replacement(
            session,
            tx_id=bank_row.id,
            lines=requested,
            token=token,
            audit_extra=extra,
            line_extra=line_extra,
            payee=payee,
            split_line_date=entry.split_line_date or entry.date,
        )
    except LedgerError:
        if explicit:
            raise
        # What the schedule split code refuses here is asked.
        _ask(
            session,
            schedule=schedule,
            bank_row=bank_row,
            own_account=own.account,
            amount=amount,
            lines=source_lines,
            entry=entry,
        )
        return None
    head_id = uuid.UUID(result["transaction_id"])
    head = session.get_one(Transaction, lineage.current_rows(session, [head_id])[head_id])
    if explicit:
        merges.move_split_entries(session, entry, head, token=token)
    return head


def _ask(
    session: Session,
    *,
    schedule: Schedule | None,
    bank_row: Transaction,
    own_account: Account,
    amount: Decimal,
    lines: Sequence[ScheduleLine | Line] | None = None,
    entry: Transaction | None = None,
) -> None:
    """The ``split`` card for the row, with the schedule's lines and the
    difference placed as the ``line`` rule places it. An open card for the
    row (a "split like last time?") takes these lines instead; a card a
    person decided stays decided."""
    from purser import lineage
    from purser import suggestions as suggestions_service

    difference_rule, difference_account_id = _difference_settings(entry, schedule)
    placement = place(
        session,
        lines=(schedule.lines if schedule is not None else []) if lines is None else lines,
        rule="line",
        difference_account_id=difference_account_id if difference_rule == "line" else None,
        amount=amount,
        currency=own_account.currency,
        own_account_id=own_account.id,
    )
    if not placement.lines:
        return
    root = lineage.correction_roots(session, [bank_row.id])[bank_row.id]
    schedule_id = schedule.id if schedule is not None else entry.schedule_id if entry else None
    draft = suggestions_service.SplitDraft.model_validate(
        {
            "transaction_id": str(bank_row.id),
            "schedule_id": str(schedule_id) if schedule_id is not None else None,
            "schedule": schedule.name
            if schedule is not None
            else (entry.description if entry is not None and schedule_id is not None else None),
            "template_id": str(entry.id) if entry is not None and schedule_id is None else None,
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


def _line_changes(session: Session, head: Transaction) -> Select[AuditLog]:
    from purser import lineage

    chain = [head.id, *lineage.correction_ancestry(session, [head.id])[head.id]]
    return (
        select(AuditLog)
        .where(
            AuditLog.action.in_(("transaction.split", "transaction.unsplit")),
            or_(AuditLog.entity_id.in_(chain), AuditLog.replacement_id.in_(chain)),
        )
        .order_by(*audit.latest_first())
    )


def _latest_lines_change(session: Session, head: Transaction) -> AuditLog | None:
    """The latest split or unsplit on the correction chain."""
    return session.scalar(_line_changes(session, head).limit(1))


def source_held_for_match(
    session: Session, head: Transaction, match: "Match"
) -> list[dict[str, Any]]:
    """Read the pre-replacement account lines even after a later split edit."""
    for event in session.scalars(_line_changes(session, head)):
        after = (event.before_after or {}).get("after") or {}
        if after.get("match_id") == str(match.id) and "source_held" in after:
            return list(after["source_held"])
    return []


def split_by(session: Session, head: Transaction, match: "Match") -> dict[str, Any] | None:
    """The audit payload of the schedule split ``match`` wrote on ``head``,
    when it is still the latest change of the row's lines; else None."""
    if head.split_account_id is None:
        return None
    latest = _latest_lines_change(session, head)
    if latest is None or latest.action != "transaction.split":
        return None
    after = (latest.before_after or {}).get("after") or {}
    if after.get("source") not in hand_entries.ENTRY_SOURCES or after.get("match_id") != str(
        match.id
    ):
        return None
    return dict(after)


def give_back(
    session: Session,
    *,
    head: Transaction,
    match: "Match",
    actor_token_id: uuid.UUID | None,
    reopened: Transaction | None = None,
) -> Transaction | None:
    """Undo of ``match``: when its schedule split is still the row's latest
    lines, release every merge that settled one of the split's entries (the
    other account's bank row is unmatched again and gets its category back),
    then remove the split, back to the category the row had before, recorded
    with its earlier source (or ``match_undone``). Lines a person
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
    held = merges.live_entries(session, [root]).get(root, [])
    if reopened is not None and reopened.split_account_id is not None:
        clearing = ledger_service.split_clearing_account(session)
        old = [
            (uuid.UUID(line["account_id"]), -Decimal(line["amount"]), line["memo"])
            for line in given.get("source_held", [])
        ]
        moves = []
        for entry, record in held:
            if record.kind != merges.KIND_FEED_ROWS:
                continue
            current = (record.account_id, Decimal(entry.amount), entry.memo)
            if current in old:
                old.remove(current)
            else:
                moves.append((record.account_id, clearing.id, Decimal(entry.amount), entry.memo))
        moves.extend((clearing.id, account, amount, memo) for account, amount, memo in old)
        if moves:
            reopened = merges._repoint_split(
                session,
                head=reopened,
                moves=moves,
                token=token,
                action="merge.restore_split_entries",
                audit_extra={"match_id": str(match.id)},
            )
        merges.move_split_entries(session, head, reopened, token=token)
    else:
        for merge_id in {record.id for _, record in held}:
            merges.unmerge(
                session, merge_id=merge_id, token=token, reason="match.unmatch", remember=False
            )
            split_backing.forget_unmerge(
                session, merges.get_merge(session, merge_id), token=token, reason="match.unmatch"
            )
    head_id = lineage.current_rows(session, [head.id])[head.id]
    previous_payee_id = given.get("previous_payee_id")
    previous_payee = session.get(Payee, uuid.UUID(previous_payee_id)) if previous_payee_id else None
    result = splits.unsplit_transaction(
        session,
        tx_id=head_id,
        token=token,
        category_ref=str(previous.id),
        origin=core.Origin.RULE,
        released_expected_id=match.expected_id,
        payee=(previous_payee.name if previous_payee else "")
        if "previous_payee_id" in given
        else None,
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
            "reason": "the match that gave this bank row its split was undone",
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
    if expected is None:
        return
    root = lineage.correction_roots(session, [head.id])[head.id]
    card = session.execute(
        select(Suggestion).where(
            Suggestion.fingerprint == suggestions_service.split_fingerprint(root),
            Suggestion.status == suggestions_service.STATUS_OPEN,
        )
    ).scalar_one_or_none()
    if card is None:
        return
    draft = card.draft or {}
    if expected.schedule_id is None:
        if draft.get("template_id") != str(expected.id):
            return
    elif draft.get("schedule_id") != str(expected.schedule_id):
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
    from purser import lineage, locks, matching, replacement, splits

    head_id = lineage.current_rows(session, [match.posted_id])[match.posted_id]
    head = session.get(Transaction, head_id)
    original = ledger_service.get_transaction(session, match.expected_id)
    reopens_pending = matching.reopened_status(session, match, original) == core.Status.PENDING
    if head is not None and (head.split_account_id is not None or reopens_pending):
        accounts = splits.destination_ids(session, head, [], include_own=reopens_pending)
        accounts |= splits.destination_ids(session, original, [], include_own=reopens_pending)
        locks.lock_accounts(session, accounts)
    elif head is not None and replacement.match_conversion(session, head, match.id) is not None:
        # Giving a converted receipt its category back takes its side off
        # the account with no feed (#1299).
        locks.lock_accounts(session, {p.account_id for p in head.postings})
    matching.lock_bank_line(session, match.posted_id)
