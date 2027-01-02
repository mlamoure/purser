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
line to the category ``difference_account_id`` names, ``uncategorized`` on one
extra line with no category yet, which the review predicate flags (the default
of a new split schedule, decision 492), ``ask`` splits nothing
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
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session, object_session

from purser import audit, hand_entries, tags
from purser import ledger as ledger_service
from purser.core import ledger as core
from purser.db import id_in
from purser.ledger import AccountClosedError, LedgerError
from purser.models import (
    Account,
    ApiToken,
    AuditLog,
    LoanTerms,
    Posting,
    Schedule,
    ScheduleLine,
    Suggestion,
    Tag,
    Transaction,
)

if TYPE_CHECKING:
    from purser.models import Match
    from purser.splits import LineInput

RULES = ("line", "category", "uncategorized", "ask")


@dataclass(frozen=True)
class Line:
    """A line resolved against its schedule's account."""

    account: Account
    amount: Decimal
    memo: str | None
    takes_difference: bool = False
    settled: bool = False
    from_loan_terms: bool = False
    # None, on a line sent for a schedule: those of the line it replaces.
    tag_ids: tuple[uuid.UUID, ...] | None = ()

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
            raise AccountClosedError(other.path)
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
            Line(
                target,
                amount,
                memo,
                line.takes_difference,
                from_loan_terms=line.from_loan_terms,
                tag_ids=line.tags,
            )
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
            tag_ids=line["tag_ids"],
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


def _shape(schedule: Schedule, session: Session | None = None) -> dict[str, Any]:
    return {
        "lines": [
            {
                "category": target_of(line.account) if line.account is not None else None,
                "amount": str(line.amount),
                "memo": line.memo,
                "takes_difference": line.takes_difference,
                "from_loan_terms": line.from_loan_terms,
                **({"tags": [tag.name for tag in tags.ordered(line.tags)]} if line.tags else {}),
            }
            for line in schedule.lines
        ],
        "on_difference": schedule.on_difference,
        "difference_target": _difference_target(schedule, session),
    }


def _difference_target(schedule: Schedule, session: Session | None = None) -> str | None:
    if schedule.difference_account_id is None:
        return None
    session = session if session is not None else object_session(schedule)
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
    them and the rule with them) and its difference rule (``on_difference`` None keeps it;
    ``difference_target`` changes only when ``difference_sent``), audited
    ``schedule.lines``. A transfer schedule takes no lines. ``line`` names
    one of the lines' targets (when the lines change and the named target is
    no longer among them, the largest line takes it again); ``category``
    needs a category; ``uncategorized`` and ``ask`` take none. A rule nobody
    said is ``_unsaid_rule``'s."""
    if lines is None and on_difference is None and not difference_sent:
        return
    before = _shape(schedule)
    configure(
        session,
        schedule,
        lines=lines,
        on_difference=on_difference,
        difference_target=difference_target,
        difference_sent=difference_sent,
        persist=True,
    )
    session.flush()
    _audit_shape(session, schedule, before, token)


def configure(
    session: Session,
    schedule: Schedule,
    *,
    lines: list[Line] | None,
    on_difference: str | None,
    difference_target: str | None,
    difference_sent: bool,
    persist: bool = False,
) -> None:
    """Set validated lines and difference fields, also on a transient rule during a preview."""
    if lines is None and on_difference is None and not difference_sent:
        return
    if lines and schedule.counterparty_account_id is not None:
        raise LedgerError("a transfer schedule takes no lines; its instances are the transfer")
    if on_difference is not None and on_difference not in RULES:
        raise LedgerError("on_difference must be line | category | uncategorized | ask")
    account = session.get(Account, schedule.account_id)
    assert account is not None
    loan_target: uuid.UUID | None = None
    if lines is not None and not lines:
        # A schedule without lines carries ``line``: the rule goes with the
        # lines, whatever was sent beside them.
        on_difference, difference_target, difference_sent = "line", None, True
    if on_difference is None:
        on_difference = _unsaid_rule(
            schedule, lines, difference_target if difference_sent else None
        )
        interest = next(
            (x.account.id for x in lines or [] if x.from_loan_terms and x.account.is_virtual), None
        )
        if on_difference == "line" and interest is not None and not difference_sent:
            loan_target = interest
    if lines is not None:
        tagged = _line_tags(session, schedule, lines)
        schedule.lines.clear()
        if persist:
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
                    tags=tagged[position],
                )
            )
    rule = on_difference if on_difference is not None else schedule.on_difference
    if rule != schedule.on_difference:
        schedule.on_difference = rule
        if not difference_sent:
            schedule.difference_account_id = None
    if loan_target is not None:
        schedule.difference_account_id = loan_target
    line_accounts = {line.account_id for line in schedule.lines}
    if difference_sent:
        if difference_target is None:
            schedule.difference_account_id = None
        elif rule == "ask":
            raise LedgerError("on_difference=ask splits nothing on its own; it takes no target")
        elif rule == "uncategorized":
            raise LedgerError(
                "on_difference=uncategorized leaves the difference with no category; it takes no"
                " target"
            )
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


def _line_tags(session: Session, schedule: Schedule, lines: list[Line]) -> list[list[Tag]]:
    """The tags of each of the schedule's new ``lines``: those sent, else
    those of the line it replaces, as on a split."""
    from purser import splits

    kept = splits.kept_tags(
        _as_split_lines(schedule.lines), [(x.target, x.amount, x.memo) for x in lines]
    )
    wanted = [kept[i] if line.tag_ids is None else line.tag_ids for i, line in enumerate(lines)]
    found = {tag.id: tag for tag in tags.by_ids(session, {i for ids in wanted for i in ids})}
    return [[found[i] for i in ids if i in found] for ids in wanted]


def _audit_shape(
    session: Session, schedule: Schedule, before: dict[str, Any], token: ApiToken | None
) -> None:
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


def _unsaid_rule(
    schedule: Schedule, lines: list[Line] | None, difference_target: str | None
) -> str | None:
    """The difference rule of a write that names none (decision 492); None
    keeps the schedule's. A schedule given its first lines leaves a
    difference uncategorized, unless something in this write says where it
    goes: a marked line, a named target, or a loan payment, whose difference
    is interest. On a schedule already ``uncategorized`` a marked line or a
    named target is that choice too."""
    first = bool(lines) and not schedule.lines
    if not first and schedule.on_difference != "uncategorized":
        return None
    said = difference_target is not None or any(line.takes_difference for line in lines or [])
    loan = any(line.account.type == "loan" for line in lines or [])
    if said or (first and loan):
        return "line"
    return "uncategorized" if first else None


def describe(schedule: Schedule) -> dict[str, Any]:
    """What REST and MCP read back: ``lines`` ({category, amount, memo,
    tags}; category null once its target was deleted), ``on_difference`` and
    ``difference_target``."""
    return {
        "lines": [
            {
                "category": target_of(line.account) if line.account is not None else None,
                "amount": core.quantize(line.amount),
                "memo": line.memo,
                "takes_difference": line.takes_difference,
                "from_loan_terms": line.from_loan_terms,
                "tags": tags.ordered(line.tags),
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
    memo) with the tags of each (``tag_ids``), the ``difference`` from the
    schedule's lines, the index of the line that took it (None: no line, or
    none left), whether that line was ``added`` for it, and whether the row is
    to be asked about instead (``ask``). ``taker`` and ``before`` are that
    line's target and amount before the difference, also when it falls to zero
    and is not written; ``broken`` says that a line could not be written."""

    lines: list[tuple[str, Decimal, str | None]]
    difference: Decimal
    took: int | None
    ask: bool
    tag_ids: list[tuple[uuid.UUID, ...]]
    marked: int | None = None
    added: bool = False
    taker: str | None = None
    before: Decimal | None = None
    broken: bool = False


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
    remainder: str | None = None,
    chosen: bool = False,
) -> Placement:
    """Where a schedule's ``lines`` and the bank ``amount``'s difference go
    under ``rule``. A line that can no longer be written (its target
    deleted, closed, of another currency, or the row's own account) is left
    out and the row is asked about.

    ``uncategorized`` puts it on one added line with no category (decision
    492). ``remainder`` (decision 308): a difference the rule does not place on a
    category line (``ask``, a ``category`` target that cannot be used, or no
    category line at all) goes on one added line to this category instead of
    asking, so account lines keep their amounts and nothing waits for a card.

    ``chosen`` (decision 493): ``difference_account_id`` is a person's choice
    for this one match, so it wins over a marked line."""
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
    tagged = [line.tag_ids or () for line, _ in usable]
    difference = core.quantize(amount) - sum((value for _, value, _ in out), Decimal(0))
    took: int | None = None
    categories = [i for i, (_, account) in enumerate(usable) if account.is_virtual]
    marked = next((i for i in categories if usable[i][0].takes_difference), None)
    if rule == "uncategorized" and remainder is None:
        remainder = _uncategorized_path(amount)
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
            rule in ("ask", "uncategorized")
            or (rule == "category" and unusable)
            or (rule != "category" and not categories)
        )
    ):
        out.append((remainder, difference, None))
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
        named = None if chosen else marked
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
    added = took is not None and took >= len(usable)
    taker = out[took][0] if took is not None else None
    before = out[took][1] - difference if took is not None and not added else None
    kept = [i for i, (_, value, _) in enumerate(out) if value != 0]
    out = [out[i] for i in kept]
    tagged = [tagged[i] if i < len(usable) else () for i in kept]
    if not out or (len(out) < 2 and not (explicit or calculated_zero)):
        ask = True
    return Placement(
        lines=out,
        difference=difference,
        took=kept.index(took) if took is not None and took in kept else None,
        ask=ask,
        tag_ids=tagged,
        marked=kept.index(marked) if marked is not None and marked in kept else None,
        added=added,
        taker=taker,
        before=before,
        broken=broken,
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


def entry_lines_many(
    session: Session,
    entries: Collection[Transaction],
    described: dict[uuid.UUID, list[dict[str, Any]]] | None = None,
) -> dict[uuid.UUID, list[Line]]:
    """The logical lines of each split, including any leg now held in
    clearing (none for a row that is no split). ``described``: their
    ``splits.describe_lines_many``, when the caller read it."""
    from purser import splits

    if described is None:
        described = splits.describe_lines_many(session, list(entries))
    lines = {entry.id: described.get(entry.id, []) for entry in entries}
    paths = {str(line["target"]).strip("[]") for found in lines.values() for line in found}
    accounts = (
        {
            str(account.path): account
            for account in session.scalars(select(Account).where(Account.path.in_(paths)))
        }
        if paths
        else {}
    )
    return {
        entry_id: [
            Line(
                accounts[str(line["target"]).strip("[]")],
                line["amount"],
                line["memo"],
                line["takes_difference"],
                line.get("merge_kind") == "feed_rows",
                tag_ids=line["tag_ids"],
            )
            for line in found
        ]
        for entry_id, found in lines.items()
    }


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
) -> str:
    """The category a split entry's difference goes to when the split itself cannot
    take it (decision 308): no category line is written, the rule is ``ask``,
    or a ``category`` target cannot be used. Under ``line`` and ``category``
    an entered occurrence's captured template still decides, as ``line``
    would place it among the template's category lines (a line dropped at
    entry because it was zero included): the marked line, else the named
    one, else the largest in the row's direction. Otherwise, and for a
    manual split, the uncategorized placeholder of the row's direction,
    which the review predicate flags on a bank row."""
    if rule not in ("ask", "uncategorized") and entry.entry_terms is not None:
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
            return target_of(chosen.account)
    return _uncategorized_path(amount)


def _uncategorized_path(amount: Decimal) -> str:
    """The uncategorized placeholder of the row's direction. Its path only: a
    preview reads this too, so whoever writes the line creates a missing
    placeholder."""
    from purser.feed.importer import UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME

    return UNCATEGORIZED_INCOME if amount > 0 else UNCATEGORIZED_EXPENSE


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
    from purser.feed.importer import _uncategorized

    terms = tx.entry_terms
    legs = hand_entries.flat_category(tx)
    if not terms or not terms.get("lines") or legs is None:
        return None
    real, category = legs
    amount = core.quantize(Decimal(real.amount))
    rule, difference_target_id = _difference_settings(tx, None)
    template = _template_lines(session, terms)
    schedule = session.get(Schedule, tx.schedule_id) if tx.schedule_id is not None else None
    if schedule is not None:
        # The terms were captured from these lines as the occurrence entered.
        for line, own in zip(template, schedule.lines, strict=True):
            line.tags = list(own.tags)
    writable = [
        line
        for line in template
        if line.account is not None
        and _writable(line, line.account, real.currency, real.account_id)
    ]
    dropped = core.quantize(
        sum((line.amount for line in template if line not in writable), Decimal(0))
    )
    if rule == "uncategorized":
        dropped = Decimal(0)  # part of the difference, on its one added line
    placement = place(
        session,
        lines=writable,
        rule=rule,
        difference_account_id=difference_target_id,
        amount=amount - dropped,
        currency=real.currency,
        own_account_id=real.account_id,
        remainder=None if rule == "uncategorized" else target_of(category.account),
    )
    if rule == "uncategorized" and placement.added:
        _uncategorized(session, income=amount > 0)
    if dropped != 0:
        placement.lines.append(
            (target_of(_uncategorized(session, income=amount > 0)), dropped, None)
        )
        placement.tag_ids.append(())
    placement.tag_ids = tags.not_off(session, tx, placement.tag_ids)
    if not placement.lines or sum(value for _, value, _ in placement.lines) != amount:
        return None
    if len(placement.lines) == 1:
        # One line left (a loan's zero interest or zero principal, decision
        # 301): an account line is a one-line split, a category line is the
        # flat row's category.
        target, _, _ = placement.lines[0]
        if core.parse_transfer_target(target) is None:
            _recategorize_entry(session, tx, category, target, token)
            if tx.schedule_id is not None:
                tags.from_only_line(
                    session,
                    tx,
                    placement.tag_ids[0],
                    by=tx.schedule_id,
                    why=tags.of_schedule(tx.schedule_id),
                    token_id=None,
                )
            return tx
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
                target=target,
                amount=value,
                memo=memo,
                takes_difference=i == placement.marked,
                tags=placement.tag_ids[i],
            )
            for i, (target, value, memo) in enumerate(placement.lines)
        ],
        token=token,
        audit_extra=extra,
        line_extra=line_extra,
    )
    if placement.added and placement.took is not None:
        # What entering wrote, so the match can put the whole difference on
        # one line while nobody has changed it (decision 493).
        tx.entry_terms = {
            **terms,
            "entered": {
                "lines": [
                    [target, str(core.quantize(value)), memo]
                    for target, value, memo in placement.lines
                ],
                "difference": placement.took,
            },
        }
        session.flush()
    return tx


def _entered_difference(entry: Transaction, lines: list[Line]) -> int | None:
    """The index in ``lines`` of the line that entering ``entry`` added for a
    difference (decision 493): None when it added none, and when a person or
    an agent changed the lines since, whose lines stay as they are."""
    entered = (entry.entry_terms or {}).get("entered")
    if entered is None:
        return None
    wrote = [(target, Decimal(value), memo) for target, value, memo in entered["lines"]]
    now = [(line.target, core.quantize(line.amount), line.memo) for line in lines]
    if Counter(wrote) != Counter(now):
        return None
    return now.index(wrote[entered["difference"]])


def _recategorize_entry(
    session: Session, tx: Transaction, leg: Posting, target: str, token: ApiToken | None
) -> None:
    """An entered occurrence whose one line left is a category: the pending
    row books to it, in place."""
    account = ledger_service.resolve_account(session, target)
    if leg.account_id == account.id:
        return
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


@dataclass
class _Settlement:
    """What ``entry``'s lines make of a bank row: ``placement``, or the one
    ``category`` left of them."""

    schedule: Schedule | None
    explicit: list[Line]
    source_lines: Sequence[ScheduleLine | Line]
    own: Posting
    amount: Decimal
    placement: Placement
    category: Account | None


def _settlement(
    session: Session,
    *,
    entry: Transaction,
    bank_row: Transaction,
    explicit: list[Line],
    chosen: Account | None = None,
) -> _Settlement | None:
    """The decision ``settle`` writes and ``preview`` shows (decision 426):
    a pure read, no lock. ``explicit``: the entry's own lines, when it is a
    split. ``chosen``: the category a person or an agent named for this
    match's difference (decision 493). None when it has no lines.

    An entered occurrence can already carry a difference line, its planned
    amount against the schedule's lines. The match then places the whole
    difference again, so one line holds it, unless someone changed the
    entry's lines or the rest would go somewhere else than that line."""
    from purser import splits

    schedule = (
        session.get(Schedule, entry.schedule_id)
        if entry.schedule_id and entry.entry_terms is None
        else None
    )
    template = schedule.lines if schedule is not None else []
    source_lines: Sequence[ScheduleLine | Line] = explicit or template
    if not source_lines:
        return None
    own = splits.own_leg(bank_row)
    assert own is not None  # the caller read a flat row
    amount = core.quantize(Decimal(own.amount))
    rule, difference_target_id = _difference_settings(entry, schedule)

    def placed(lines: Sequence[ScheduleLine | Line]) -> Placement:
        if chosen is not None:
            return _place_chosen(
                session, lines=lines, chosen=chosen, amount=amount, own=own, explicit=bool(explicit)
            )
        return place(
            session,
            lines=lines,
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

    placement = placed(source_lines)
    entered = _entered_difference(entry, explicit) if placement.difference != 0 else None
    if entered is not None:
        rest = [line for i, line in enumerate(explicit) if i != entered]
        whole = placed(rest)
        if (
            chosen is not None
            or whole.difference == 0
            or (rule != "line" and whole.added and whole.taker == explicit[entered].target)
        ):
            source_lines, placement = rest, whole
    if not explicit and len(placement.lines) > splits.MAX_LINES:
        placement.ask = True  # the line added for the difference is one too many
    category = None
    if len(placement.lines) == 1 and not placement.ask:  # a split needs two
        target = placement.lines[0][0]
        if core.parse_transfer_target(target) is None:
            category = ledger_service.resolve_account(session, target)
    return _Settlement(schedule, explicit, source_lines, own, amount, placement, category)


def _place_chosen(
    session: Session,
    *,
    lines: Sequence[ScheduleLine | Line],
    chosen: Account,
    amount: Decimal,
    own: Posting,
    explicit: bool,
) -> Placement:
    """The difference in the category someone named for this match (decision
    493), whatever the schedule's rule: on the line that already has it, else
    on one added line."""
    among = any(line.account is not None and line.account.id == chosen.id for line in lines)
    return place(
        session,
        lines=lines,
        rule="line" if among else "category",
        difference_account_id=chosen.id,
        amount=amount,
        currency=own.currency,
        own_account_id=own.account_id,
        explicit=explicit,
        remainder=target_of(chosen),
        chosen=True,
    )


def difference_category(session: Session, ref: str, account: Account) -> Account:
    """The category ``ref`` (an id or a path) names for a match's difference
    on ``account``."""
    category = ledger_service.resolve_account(session, ref)
    if not category.is_virtual:
        raise LedgerError(f"{category.path} is an account; the difference goes to a category")
    ledger_service.refuse_system_account(category)
    ledger_service.check_category_currency(account.currency, category)
    return category


def can_keep(schedule: Schedule | None) -> bool:
    """Whether a choice for one match's difference can be the schedule's from
    now on: it has lines, and occurrences to come."""
    from purser.core import forecasting

    return (
        schedule is not None
        and bool(schedule.lines)
        and schedule.ended_at is None
        and schedule.status == "active"
        and not forecasting.is_once(schedule.rrule)
    )


def keep_difference(
    session: Session, schedule: Schedule, chosen: Account, *, token: ApiToken | None
) -> None:
    """Make ``chosen`` where the schedule's difference goes from now on
    (decision 493): on its line when it is one of them, else on a line of its
    own. The mark follows. Occurrences already entered keep the terms they
    were entered with. Audited ``schedule.lines``. The caller holds the
    schedule."""
    before = _shape(schedule)
    marked = any(line.takes_difference for line in schedule.lines)
    taker = next((line for line in schedule.lines if line.account_id == chosen.id), None)
    schedule.on_difference = "line" if taker is not None else "category"
    schedule.difference_account_id = chosen.id
    for line in schedule.lines:
        line.takes_difference = marked and line is taker
    session.flush()
    _audit_shape(session, schedule, before, token)
    # A change offered for the rule the schedule had is no longer about it.
    from purser import schedule_changes

    schedule_changes.withdraw_changed(
        session, schedule, actor=token.id if token is not None else None
    )


def preview(
    session: Session,
    items: Collection[tuple[Transaction, Transaction, list[Line]]],
    *,
    chosen: Account | None = None,
) -> list[Placement | Account | None]:
    """What ``settle`` would make now of each (entry, bank row, the entry's
    own lines) (decision 426), writing and locking nothing: the lines it
    writes, the one category left of them, or with ``ask`` the lines the row's
    split card would propose. None: the entry's lines change nothing (it has
    none, or the row's card was already decided)."""
    from purser import lineage
    from purser import suggestions as suggestions_service

    # Held in the session until the end, so ``place`` finds them there.
    named = _named_accounts(session, [entry for entry, _, _ in items])
    found = [
        (
            entry,
            bank_row,
            _settlement(session, entry=entry, bank_row=bank_row, explicit=lines, chosen=chosen),
        )
        for entry, bank_row, lines in items
    ]
    asking = {row.id for _, row, made in found if made is not None and made.placement.ask}
    decided: set[uuid.UUID] = set()
    if asking:
        cards = {
            suggestions_service.split_fingerprint(root): row_id
            for row_id, root in lineage.correction_roots(session, asking).items()
        }
        decided = {
            cards[fingerprint]
            for fingerprint in session.scalars(
                select(Suggestion.fingerprint).where(
                    Suggestion.fingerprint.in_(cards),
                    Suggestion.status != suggestions_service.STATUS_OPEN,
                )
            )
        }

    def made_of(
        entry: Transaction, bank_row: Transaction, made: _Settlement | None
    ) -> Placement | Account | None:
        if made is None:
            return None
        if made.category is not None:
            return made.category
        if not made.placement.ask:
            return made.placement
        if bank_row.id in decided:
            return None  # ``_ask`` leaves a decided card decided
        asked = _asked_placement(
            session,
            entry=entry,
            schedule=made.schedule,
            lines=made.source_lines,
            amount=made.amount,
            own=made.own,
            chosen=chosen,
        )
        return replace(asked, ask=True) if asked.lines else None

    out = [made_of(*item) for item in found]
    del named
    return out


def _named_accounts(session: Session, entries: Collection[Transaction]) -> list[Account]:
    """The accounts the entries' difference settings and captured lines name
    by id, read at once."""
    ids: set[uuid.UUID] = set()
    for entry in entries:
        schedule = (
            session.get(Schedule, entry.schedule_id)
            if entry.schedule_id and entry.entry_terms is None
            else None
        )
        _, target = _difference_settings(entry, schedule)
        if target is not None:
            ids.add(target)
        for line in (entry.entry_terms or {}).get("lines", []):
            if line["account_id"]:
                ids.add(uuid.UUID(line["account_id"]))
    return list(session.scalars(select(Account).where(id_in(Account.id, ids)))) if ids else []


def settle(
    session: Session,
    *,
    entry: Transaction,
    bank_row: Transaction,
    lines: list[Line],
    token: ApiToken | None,
    provenance: dict[str, Any],
    payee: str | None = None,
    chosen: Account | None = None,
) -> Transaction | Account | None:
    """Apply the matched entry's lines to the bank row (``lines``: the
    entry's own, when it is a split; ``chosen``: the category named for this
    match's difference).

    An entry that is already a split (an entered occurrence, decision 308,
    or a manual split, decision 248) keeps its account lines as written: a
    difference goes where the rule says, and when the rule would ask it goes
    on one added line (``_remainder_category``). A planned occurrence's
    template splits the bank row, pending or posted, and can ask.
    """
    from purser import lineage, merges, splits
    from purser.categorize import UNCATEGORIZED_PATHS

    found = _settlement(session, entry=entry, bank_row=bank_row, explicit=lines, chosen=chosen)
    if found is None:
        return None
    placement = found.placement
    placement.tag_ids = tags.not_off(
        session, bank_row, placement.tag_ids, entry=entry if found.explicit else None
    )
    if found.category is not None:
        match_id = provenance.get("match_id")
        reason = {"match_id": match_id} if match_id else {"pending_id": str(entry.stable_id)}
        (by,) = reason.values()
        tags.from_only_line(
            session,
            bank_row,
            placement.tag_ids[0],
            by=uuid.UUID(by),
            why=tags.carried_from(entry, reason),
            token_id=token.id if token is not None else None,
        )
        return found.category
    schedule, explicit, source_lines = found.schedule, found.explicit, found.source_lines
    own, amount = found.own, found.amount
    if not explicit and not placement.ask:
        placement.ask = not _destinations_free(session, placement.lines, own.account_id)
    if placement.ask:
        _ask(
            session,
            schedule=schedule,
            bank_row=bank_row,
            own=own,
            amount=amount,
            lines=source_lines,
            entry=entry,
            chosen=chosen,
        )
        return None
    if placement.added and placement.took is not None:
        added = placement.lines[placement.took][0]
        if added in UNCATEGORIZED_PATHS:
            from purser.feed.importer import UNCATEGORIZED_INCOME, _uncategorized

            _uncategorized(session, income=added == UNCATEGORIZED_INCOME)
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
                tags=placement.tag_ids[i],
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
            own=own,
            amount=amount,
            lines=source_lines,
            entry=entry,
            chosen=chosen,
        )
        return None
    head_id = uuid.UUID(result["transaction_id"])
    head = session.get_one(Transaction, lineage.current_rows(session, [head_id])[head_id])
    if explicit:
        merges.move_split_entries(session, entry, head, token=token)
    return head


def _asked_placement(
    session: Session,
    *,
    entry: Transaction,
    schedule: Schedule | None,
    lines: Sequence[ScheduleLine | Line],
    amount: Decimal,
    own: Posting,
    chosen: Account | None = None,
) -> Placement:
    """The lines a split card proposes: the difference placed as the ``line``
    rule places it, or in the category named for this match."""
    if chosen is not None:
        return _place_chosen(
            session, lines=lines, chosen=chosen, amount=amount, own=own, explicit=False
        )
    rule, difference_account_id = _difference_settings(entry, schedule)
    return place(
        session,
        lines=lines,
        rule="line",
        difference_account_id=difference_account_id if rule == "line" else None,
        amount=amount,
        currency=own.account.currency,
        own_account_id=own.account_id,
    )


def card_tags(
    session: Session,
    schedule_id: uuid.UUID | None,
    lines: list[tuple[str, Decimal, str | None]],
    tx: Transaction,
) -> list[tuple[uuid.UUID, ...]]:
    """The tags of an accepted split card's ``lines`` for ``tx``: of the
    schedule's line each one stands for, when the card proposed a schedule's
    lines."""
    from purser import splits

    schedule = session.get(Schedule, schedule_id) if schedule_id is not None else None
    found = splits.kept_tags(_as_split_lines(schedule.lines) if schedule else [], lines)
    return tags.not_off(session, tx, found)


def _as_split_lines(lines: Sequence[ScheduleLine]) -> list[dict[str, Any]]:
    """A schedule's lines as ``splits.kept_tags`` reads a split's."""
    return [
        {
            "target": target_of(line.account) if line.account is not None else None,
            "amount": line.amount,
            "memo": line.memo,
            "tag_ids": line.tag_ids,
        }
        for line in lines
    ]


def _ask(
    session: Session,
    *,
    schedule: Schedule | None,
    bank_row: Transaction,
    own: Posting,
    amount: Decimal,
    lines: Sequence[ScheduleLine | Line],
    entry: Transaction,
    chosen: Account | None = None,
) -> None:
    """The ``split`` card for the row, with the schedule's lines and the
    difference placed as the ``line`` rule places it. An open card for the
    row (a "split like last time?") takes these lines instead; a card a
    person decided stays decided."""
    from purser import lineage
    from purser import suggestions as suggestions_service

    placement = _asked_placement(
        session,
        entry=entry,
        schedule=schedule,
        lines=lines,
        amount=amount,
        own=own,
        chosen=chosen,
    )
    if not placement.lines:
        return
    own_account = own.account
    root = lineage.correction_roots(session, [bank_row.id])[bank_row.id]
    schedule_id = schedule.id if schedule is not None else entry.schedule_id
    draft = suggestions_service.SplitDraft.model_validate(
        {
            "transaction_id": str(bank_row.id),
            "schedule_id": str(schedule_id) if schedule_id is not None else None,
            "schedule": schedule.name
            if schedule is not None
            else (entry.description if schedule_id is not None else None),
            "template_id": str(entry.id) if schedule_id is None else None,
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
    """The latest change of the lines on ``head``'s bank line: a split, an
    unsplit, or a reviewed edit that wrote other lines or line memos (one of
    the payee alone leaves them as they were)."""

    def lines(row_id: uuid.UUID | None) -> Counter[tuple[Any, ...]]:
        # From the rows: the audit's shape has no memos.
        return Counter(
            session.execute(
                select(
                    Posting.account_id, Posting.amount, Posting.memo, Posting.takes_difference
                ).where(Posting.transaction_id == row_id)
            )
            .tuples()
            .all()
        )

    for entry in hand_entries.line_history(session, head, also=("transaction.split",)):
        if entry.action in ("transaction.split", "transaction.unsplit"):
            return entry
        if entry.action == "transaction.historical_correction" and lines(entry.entity_id) != lines(
            entry.replacement_id
        ):
            return entry
    return None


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
    payee: str | None = None,
    reopened: Transaction | None = None,
) -> Transaction | None:
    """Undo of ``match``: when its schedule split is still the row's latest
    lines, release every merge that settled one of the split's entries (the
    other account's bank row is unmatched again and gets its category back),
    then remove the split, back to the category the row had before, recorded
    with its earlier source (or ``match_undone``). Lines a person
    or an agent wrote since stay. ``payee`` is the payee given back with the
    lines (``replacement.undo``). Returns the row, or None when the lines were
    not given back."""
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
                session,
                merge_id=merge_id,
                token=token,
                reason=merges.REASON_MATCH_UNDONE,
                remember=False,
            )
            split_backing.forget_unmerge(
                session,
                merges.get_merge(session, merge_id),
                token=token,
                reason=merges.REASON_MATCH_UNDONE,
            )
    head_id = lineage.current_rows(session, [head.id])[head.id]
    result = splits.unsplit_transaction(
        session,
        tx_id=head_id,
        token=token,
        category_ref=str(previous.id),
        origin=core.Origin.RULE,
        released_expected_id=match.expected_id,
        payee=payee,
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
            "reason": "the match that gave this bank transaction its split was undone",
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
