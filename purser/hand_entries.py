"""Manual transactions (#824, DESIGN §5): rows a person or an agent entered ahead of
the bank, waiting for the bank's row to settle them.

A manual transaction is an open expected or pending single-account row entered
by a person (origin ``human``) or an agent (origin ``agent``), or an expected
transfer they entered. The other
schedule-less expected rows are not: a manual import's uncleared rows (origin
``import``) are plain expected rows. The copy an undone match leaves of a hand
entry keeps the entry's origin, so it is still a manual transaction; the copy of any
other row is origin ``system``.

**Late.** A purchase is entered after the fact (dated on or before the day it
was entered), and the bank usually posts it a day or more later, so such an
entry is not late until its date is further back than the household's entry
match window (``appsettings.entry_match_days``, decision 222) plus
``HAND_ENTRY_LAG_DAYS`` (``grace_days``): a bank row dated at the window's
edge still settles it, but it reaches the feed after its own date and matching
runs once a day. An entry dated after the day it was entered (a one-off bill
recorded ahead) is late from the day after its date, as every other expected
row is. ``is_late`` and ``late_clause`` are that one rule, in Python and in
SQL; the late-bills count, the Needs attention list and the ``bill.late``
event all read it. A late row is one of two things in Needs attention
(#1188, decision 232, ``purser.expected``): an entry entered after the fact
(``waits_for_the_bank``) is an Unmatched entry, every other late row a Late
bill.

**Settled.** When a flat manual transaction settles against a bank row, the bank row
takes the entry's category (``take_entry_category``, decision 177): the person
named this very transaction. A schedule's flat occurrence passes its category
the same way (decision 189): the schedule is their standing instruction. A
category a person or an agent already chose on the bank row stays. Undoing
the match gives the bank row back the category it had before
(``restore_entry_category``), unless a person changed it since.

**Transfers.** ``refuse_one_sided_transfer`` keeps out the expected transfer
that would lose a side: with a bank feed on one account only, the matcher
settles the entry against that account's one-sided row and the other account
never gets its side. Such a transfer is recorded pending instead (decision
223): it counts on both accounts at once, and the fed account's bank row
joins it by the waiting-side rule (decision 196).
"""

import uuid
from datetime import date as date_type
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, Date, and_, cast, func, not_, or_, select
from sqlalchemy.orm import Session

from purser import appsettings, audit, clock
from purser.models import Account, ApiToken, AuditLog, Posting, Transaction

if TYPE_CHECKING:
    from purser.models import Match

HAND_ENTRY_ORIGINS = ("human", "agent")

# Days a bank row can take to reach the feed after its own date, and the
# matcher to run on it (once a day): a bank row dated at the date window's
# edge still matches, but it arrives later than its date.
HAND_ENTRY_LAG_DAYS = 2


def grace_days() -> int:
    """Days past its date a manual transaction entered after the fact waits for the
    bank before it is late: the household's entry match window (the farthest
    a bank row's date may be from the entry's and still settle it, decision
    222) plus the feed's lag."""
    return appsettings.entry_match_days() + HAND_ENTRY_LAG_DAYS


# The provenance ``source`` the bank row's category carries once a manual transaction
# gave it (the register tags it "manual", #981).
SOURCE_HAND_ENTRY = "hand_entry"

# The provenance ``source`` of the category a person chose on a pending row,
# which its posted successor took when the bank posted it (#824 round 3): a
# person's (or an agent's) choice, tagged "manual" like a manual transaction's (#981).
SOURCE_PERSON = "person"

# The provenance ``source`` the bank row's category carries once a schedule's
# occurrence gave it (#1079, decision 189): the schedule is the person's (or
# their agent's) standing instruction for every occurrence.
SOURCE_SCHEDULE = "schedule"

# The categorize sources that are a person's (or an agent's) decision rather
# than automation's: apply-history and the carry-over leave them alone.
PERSON_SOURCES = (SOURCE_HAND_ENTRY, SOURCE_PERSON, SOURCE_SCHEDULE)

# The sources a settled entry gives (rather than a person's own choice on the
# row): undoing the match takes them back (decision 189).
ENTRY_SOURCES = (SOURCE_HAND_ENTRY, SOURCE_SCHEDULE)

# The source recorded when an undone match gives back a category no writer
# recorded a source for (the uncategorized placeholder, a row's category from
# before provenance was kept): automation's, so no "manual" tag.
SOURCE_MATCH_UNDONE = "match_undone"


def entered_by_hand(tx: Transaction) -> bool:
    """A row a person or an agent entered with no schedule, whatever its
    status now (a settled entry is void)."""
    return tx.schedule_id is None and tx.origin in HAND_ENTRY_ORIGINS


def has_one_real_account(tx: Transaction) -> bool:
    return (
        tx.split_account_id is not None or sum(not p.account.is_virtual for p in tx.postings) == 1
    )


def one_real_account_clause(transaction: Any = Transaction) -> ColumnElement[bool]:
    return or_(
        transaction.split_account_id.is_not(None),
        (
            select(func.count(Posting.id))
            .join(Account, Account.id == Posting.account_id)
            .where(Posting.transaction_id == transaction.id, Account.is_virtual.is_(False))
            .correlate(transaction)
            .scalar_subquery()
            == 1
        ),
    )


def is_hand_entry(tx: Transaction) -> bool:
    """An open expected or pending row entered by a person or an agent."""
    return (
        entered_by_hand(tx)
        and tx.superseded_by is None
        and (tx.status == "expected" or (tx.status == "pending" and has_one_real_account(tx)))
    )


def hand_entry_clause() -> ColumnElement[bool]:
    """``is_hand_entry`` as a WHERE clause on ``Transaction``."""
    return and_(
        or_(
            Transaction.status == "expected",
            and_(Transaction.status == "pending", one_real_account_clause()),
        ),
        Transaction.superseded_by.is_(None),
        Transaction.schedule_id.is_(None),
        Transaction.origin.in_(HAND_ENTRY_ORIGINS),
    )


def entered_on(tx: Transaction) -> date_type:
    """The ledger day ``tx`` was first entered: ``entered_on`` on the copy
    an undone match leaves of a manual transaction (#824 round 4), else the day of
    its ``created_at``."""
    return tx.entered_on if tx.entered_on is not None else clock.ledger_date(tx.created_at)


def waits_for_the_bank(tx: Transaction) -> bool:
    """A manual transaction dated on or before the ledger day it was entered: a
    purchase recorded after the fact, which the bank posts later."""
    return is_hand_entry(tx) and tx.date <= entered_on(tx)


def is_late(tx: Transaction, today: date_type) -> bool:
    """Whether an open expected row is late on ``today``: a manual transaction
    entered after the fact once its date is more than the grace further
    back, any other row from the day after its date. Whether a proposal
    holds it is the caller's question."""
    grace = grace_days() if waits_for_the_bank(tx) else 0
    return (today - tx.date).days > grace


def _entered_day() -> ColumnElement[date_type]:
    """SQL: ``entered_on`` — the ledger day the enclosing row was first
    entered."""
    return func.coalesce(
        Transaction.entered_on,
        cast(func.timezone(clock.timezone_name(), Transaction.created_at), Date),
    )


def waits_clause() -> ColumnElement[bool]:
    """``waits_for_the_bank`` as a WHERE clause on ``Transaction``."""
    return and_(hand_entry_clause(), Transaction.date <= _entered_day())


def late_clause(today: date_type) -> ColumnElement[bool]:
    """``is_late`` as a WHERE clause on ``Transaction``."""
    waits = waits_clause()
    return or_(
        and_(not_(waits), Transaction.date < today),
        and_(waits, Transaction.date < today - timedelta(days=grace_days())),
    )


# ---------------------------------------------------------------------------
# Transfers that would lose a side (#824 round 2, item 1)
# ---------------------------------------------------------------------------


def sends_own_rows(account: Account) -> bool:
    """Whether something on ``account`` waits for that account's own bank
    row: it has a feed and is not a loan or property, whose register follows
    the balance its feed reports (decisions 190 and 406). A transfer's side
    there never waits, as on an account with no feed (#1299): the other
    account's bank row is the whole transfer. A split entry there never
    waits either. A lender's row of exactly that amount still joins."""
    from purser import assets

    return account.connection_id is not None and account.type not in assets.VALUE_CHANGE_TYPES


def feed_on_one_side(first: Account, second: Account) -> bool:
    """Whether exactly one of a transfer's two accounts sends its own bank
    rows (``sends_own_rows``): the shape whose ``expected`` entry would lose
    a side, because only one bank's row can ever arrive for it."""
    return sends_own_rows(first) != sends_own_rows(second)


def one_sided_transfer_refusal(
    *, status: str, schedule_id: uuid.UUID | None, from_account: Account, to_account: Account
) -> str | None:
    """Why an ``expected`` transfer with no schedule between these accounts
    cannot be saved, or None when it can: a bank feed on exactly one of the
    two accounts. It says what to do instead (decision 223): record it as
    pending, so it counts on both accounts now and the fed account's bank
    row joins it when it arrives (the waiting-side rule, decision 196)."""
    if status != "expected" or schedule_id is not None:
        return None
    if not feed_on_one_side(from_account, to_account):
        return None
    fed = from_account if sends_own_rows(from_account) else to_account
    return (
        f"Only {fed.name}'s bank sends a row for this transfer, so this can't wait for the "
        f"bank. Record it as pending: it counts on both accounts now, and the bank's row on "
        f"{fed.name} joins it when it arrives."
    )


def refuse_one_sided_transfer(
    *, status: str, schedule_id: uuid.UUID | None, from_account: Account, to_account: Account
) -> None:
    """Refuse (``LedgerError``: 422 over REST, a tool error over MCP) the
    expected transfer that would lose a side: no schedule, and a bank feed on
    exactly one of its accounts. The matcher would settle it against that
    account's one-sided bank row and the other account would never get its
    side; recorded pending it keeps both (decision 223). Schedule instances
    are not this rule's (decision 65 covers them)."""
    from purser.ledger.errors import LedgerError

    refusal = one_sided_transfer_refusal(
        status=status, schedule_id=schedule_id, from_account=from_account, to_account=to_account
    )
    if refusal is not None:
        raise LedgerError(refusal)


# ---------------------------------------------------------------------------
# A settled manual transaction gives the bank row its category (#824 round 2, item 2)
# ---------------------------------------------------------------------------


def flat_category(tx: Transaction) -> tuple[Posting, Posting] | None:
    """(real leg, category leg) of a flat row: one real leg, one category
    leg that is no system account, not a split; None for any other shape."""
    from purser.ledger.accounts import is_system_account

    if tx.split_account_id is not None or len(tx.postings) != 2:
        return None
    real = [p for p in tx.postings if not p.account.is_virtual]
    virtual = [p for p in tx.postings if p.account.is_virtual]
    if len(real) != 1 or len(virtual) != 1 or is_system_account(virtual[0].account):
        return None
    return real[0], virtual[0]


def _posting_accounts(shape: dict[str, Any] | None) -> set[str]:
    return {p["account_id"] for p in (shape or {}).get("postings") or []}


def category_chosen_by_person(session: Session, row: Transaction) -> bool:
    """Whether the category ``row`` carries now is one a person or an agent
    chose (their recategorization, an earlier manual transaction, or a person's
    choice on the pending row it posted from), rather than one a rule, payee
    memory or the AI classifier set, or none at all.

    Read from the row's own history, newest first: a ``transaction.categorize``
    audit is automation (source rule, deterministic or ai) unless its source
    is a manual transaction or a person (``PERSON_SOURCES``); a person's
    ``transaction.update`` of the pending row in place, or a person's
    correction (``transaction.correct``) whose replacement is this row,
    counts when it changed the category leg. An explicit category selection
    on a pending row also counts when the posting already had that category.
    A description edit alone walks on to the earlier choice. With no record
    left (the audit retention pruned it) a row an automated writer made
    (origin ``rule``) is automation and any other row keeps its category:
    changing a person's choice is the one wrong answer."""
    return _category_choice(session, row)[0] is not None


def _category_choice(session: Session, row: Transaction) -> tuple[str | None, AuditLog | None]:
    """``category_chosen_by_person``'s reading, with what decided it: the
    kind — ``hand_entry``, ``person`` (an audit shows a person's or an
    agent's choice), ``kept`` (no record left, and the row is no rule's), or
    None (automation, or no category) — and the deciding audit entry."""
    from purser.categorize import UNCATEGORIZED_PATHS

    legs = flat_category(row)
    if legs is None or legs[1].account.path in UNCATEGORIZED_PATHS:
        return None, None
    current: uuid.UUID | None = row.id
    origin = row.origin
    for _hop in range(64):  # a correction chain is a handful of rows long
        if current is None:
            break
        entries = session.execute(
            select(AuditLog)
            .where(
                or_(
                    and_(
                        AuditLog.entity_id == current,
                        AuditLog.action.in_(("transaction.categorize", "transaction.update")),
                    ),
                    and_(
                        AuditLog.replacement_id == current,
                        AuditLog.action.in_(("transaction.categorize", "transaction.correct")),
                    ),
                )
            )
            .order_by(*audit.latest_first())
        ).scalars()
        replaced: uuid.UUID | None = None
        for entry in entries:
            change = entry.before_after or {}
            after = change.get("after") or {}
            if entry.action == "transaction.categorize":
                source = after.get("source")
                return (str(source), entry) if source in PERSON_SOURCES else (None, entry)
            if after.get("source") == SOURCE_PERSON or _posting_accounts(
                change.get("before")
            ) != _posting_accounts(after):
                return SOURCE_PERSON, entry
            if entry.action == "transaction.correct" and replaced is None:
                # The person's correction kept the category: it came from
                # the row the correction replaced.
                replaced = entry.entity_id
        if replaced is None:
            break
        previous = session.get(Transaction, replaced)
        origin = previous.origin if previous is not None else origin
        current = replaced
    return ("kept", None) if origin != "rule" else (None, None)


def category_source(session: Session, row: Transaction) -> str | None:
    """Where the category ``row`` carries came from, as its history records
    it: ``hand_entry``, ``person`` or ``schedule`` for a person's (or an
    agent's) choice, ``person`` too when no record is left of a row no rule
    made (``category_chosen_by_person`` keeps that one as well), else the
    source automation recorded (``rule``, ``deterministic``, ``ai``), or None
    when nothing records one. A posted row that takes a pending's category
    takes this source with it (decision 219), so the category reads, and is
    protected, as it was on the pending."""
    kind, entry = _category_choice(session, row)
    if kind == "kept":
        return SOURCE_PERSON
    if kind is not None:
        return kind
    if entry is not None and entry.action == "transaction.categorize":
        source = ((entry.before_after or {}).get("after") or {}).get("source")
        return str(source) if source else None
    return None


def payee_chosen_by_person(session: Session, row: Transaction) -> bool:
    """Read an explicit payee selection independently of the category."""
    from purser import lineage

    ids = [row.id, *lineage.correction_ancestry(session, [row.id])[row.id]]
    entries = session.scalars(
        select(AuditLog)
        .where(
            AuditLog.actor_token_id.is_not(None),
            AuditLog.action.in_(("transaction.update", "transaction.correct")),
            or_(AuditLog.entity_id.in_(ids), AuditLog.replacement_id.in_(ids)),
        )
        .order_by(*audit.latest_first())
    )
    return any(
        ((entry.before_after or {}).get("after") or {}).get("payee_selected") for entry in entries
    )


def _pending_choice(session: Session, row: Transaction) -> tuple[Transaction, AuditLog] | None:
    """The pending row ``row`` posted from, when a person (or an agent)
    chose that pending's category — and the audit that shows it. The bank
    posts a pending as a new row (decision 69), so a person's choice on the
    pending is their choice for the posted row too (#824 round 3). Only a
    recorded choice counts: a pending's category with no record left may be
    the feed's own."""
    from purser import lineage

    for earlier_id in lineage.ancestry(session, [row.id])[row.id]:
        earlier = session.get(Transaction, earlier_id)
        if earlier is None or earlier.status != "void" or earlier.superseded_by is None:
            continue  # a correction's original, not an earlier sighting
        kind, entry = _category_choice(session, earlier)
        if kind == SOURCE_PERSON and entry is not None:
            return earlier, entry
        return None
    return None


def _author(session: Session, entry: Transaction) -> ApiToken | None:
    return session.get(ApiToken, entry.created_by) if entry.created_by is not None else None


def _entry_provenance(
    session: Session, entry: Transaction, match: "Match"
) -> tuple[dict[str, Any], ApiToken | None, Any] | None:
    """(provenance, actor, origin) of what ``entry`` gives the bank row it
    settled, or None when it gives nothing (an import's uncleared row).

    A manual transaction names this very transaction, by its author (decision 177);
    a schedule's occurrence is the schedule's standing instruction, recorded
    by whoever confirmed the match: the person or agent who decided it, else
    the matcher itself (decision 189)."""
    from purser.core import ledger as core
    from purser.ledger.tx_create import _actor_origin
    from purser.models import Schedule

    if entered_by_hand(entry):
        return (
            {
                "source": SOURCE_HAND_ENTRY,
                "hand_entry_id": str(entry.id),
                "match_id": str(match.id),
                "reason": f"settled against the manual transaction {entry.id}",
            },
            _author(session, entry),
            core.Origin(entry.origin),
        )
    if entry.schedule_id is None:
        return None
    schedule = session.get(Schedule, entry.schedule_id) if entry.entry_terms is None else None
    name = schedule.name if schedule is not None else entry.description or str(entry.schedule_id)
    token = session.get(ApiToken, match.decided_by) if match.decided_by is not None else None
    return (
        {
            "source": SOURCE_SCHEDULE,
            "schedule_id": str(entry.schedule_id),
            "occurrence_id": str(entry.id),
            "match_id": str(match.id),
            "reason": f"settled the {entry.date.isoformat()} occurrence of the schedule {name}",
        },
        token,
        _actor_origin(token),
    )
