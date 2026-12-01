"""Hand entries (#824, DESIGN §5): rows a person or an agent entered ahead of
the bank, waiting for the bank's row to settle them.

A hand entry is an open ``expected`` row that no schedule made and that a
person (origin ``human``) or an agent (origin ``agent``) entered. The other
schedule-less expected rows are not: a manual import's uncleared rows (origin
``import``) are plain expected rows. The copy an undone match leaves of a hand
entry keeps the entry's origin, so it is still a hand entry; the copy of any
other row is origin ``system``.

**Late.** A purchase is entered after the fact (dated on or before the day it
was entered), and the bank usually posts it a day or more later, so such an
entry is not late until its date is further back than the matcher's date
window plus ``HAND_ENTRY_LAG_DAYS``: a bank row dated at the window's edge
still settles it, but it reaches the feed after its own date and matching runs
once a day. An entry dated after the day it was entered (a one-off bill
recorded ahead) is late from the day after its date, as every other expected
row is. ``is_late`` and ``late_clause`` are that one rule, in Python and in
SQL; the late-bills count, the Needs attention list and the ``bill.late``
event all read it.

**Settled.** When a flat hand entry settles against a bank row, the bank row
takes the entry's category (``take_entry_category``, decision 177): the person
named this very transaction. A category a person or an agent already chose on
the bank row stays.

**Transfers.** ``refuse_one_sided_transfer`` keeps out the expected transfer
that would lose a side: with a bank feed on one account only, the matcher
settles the entry against that account's one-sided row and the other account
never gets its side.
"""

import uuid
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, Date, and_, cast, func, not_, or_, select
from sqlalchemy.orm import Session

from purser import audit, clock
from purser.core import matching as core_matching
from purser.models import Account, ApiToken, AuditLog, Posting, Transaction

if TYPE_CHECKING:
    from purser.models import Match

HAND_ENTRY_ORIGINS = ("human", "agent")

# Days a bank row can take to reach the feed after its own date, and the
# matcher to run on it (once a day): a bank row dated at the date window's
# edge still matches, but it arrives later than its date.
HAND_ENTRY_LAG_DAYS = 2

# Days past its date a hand entry entered after the fact waits for the bank
# before it is late: the matcher's date window (the farthest a bank row's
# date may lag the entry's and still be a candidate to settle it) plus the
# feed's lag.
HAND_ENTRY_GRACE_DAYS = core_matching.DATE_WINDOW_DAYS + HAND_ENTRY_LAG_DAYS

# The provenance ``source`` the bank row's category carries once a hand entry
# gave it (the register tags it "manual", #981).
SOURCE_HAND_ENTRY = "hand_entry"

# The provenance ``source`` of the category a person chose on a pending row,
# which its posted successor took when the bank posted it (#824 round 3): a
# person's (or an agent's) choice, tagged "manual" like a hand entry's (#981).
SOURCE_PERSON = "person"

# The categorize sources that are a person's (or an agent's) decision rather
# than automation's: apply-history and the carry-over leave them alone.
PERSON_SOURCES = (SOURCE_HAND_ENTRY, SOURCE_PERSON)


def entered_by_hand(tx: Transaction) -> bool:
    """A row a person or an agent entered with no schedule, whatever its
    status now (a settled entry is void)."""
    return tx.schedule_id is None and tx.origin in HAND_ENTRY_ORIGINS


def is_hand_entry(tx: Transaction) -> bool:
    """An open expected row with no schedule, entered by a person or an agent."""
    return tx.status == "expected" and entered_by_hand(tx)


def hand_entry_clause() -> ColumnElement[bool]:
    """``is_hand_entry`` as a WHERE clause on ``Transaction``."""
    return and_(
        Transaction.status == "expected",
        Transaction.schedule_id.is_(None),
        Transaction.origin.in_(HAND_ENTRY_ORIGINS),
    )


def entered_on(tx: Transaction) -> date_type:
    """The ledger day ``tx`` was first entered: ``entered_on`` on the copy
    an undone match leaves of a hand entry (#824 round 4), else the day of
    its ``created_at``."""
    return tx.entered_on if tx.entered_on is not None else clock.ledger_date(tx.created_at)


def waits_for_the_bank(tx: Transaction) -> bool:
    """A hand entry dated on or before the ledger day it was entered: a
    purchase recorded after the fact, which the bank posts later."""
    return is_hand_entry(tx) and tx.date <= entered_on(tx)


def is_late(tx: Transaction, today: date_type) -> bool:
    """Whether an open expected row is late on ``today``: a hand entry
    entered after the fact once its date is more than the grace further
    back, any other row from the day after its date. Whether a proposal
    holds it is the caller's question."""
    grace = HAND_ENTRY_GRACE_DAYS if waits_for_the_bank(tx) else 0
    return (today - tx.date).days > grace


def _entered_day() -> ColumnElement[date_type]:
    """SQL: ``entered_on`` — the ledger day the enclosing row was first
    entered."""
    return func.coalesce(
        Transaction.entered_on,
        cast(func.timezone(clock.timezone_name(), Transaction.created_at), Date),
    )


def late_clause(today: date_type) -> ColumnElement[bool]:
    """``is_late`` as a WHERE clause on ``Transaction``."""
    waits = and_(hand_entry_clause(), Transaction.date <= _entered_day())
    return or_(
        and_(not_(waits), Transaction.date < today),
        and_(waits, Transaction.date < today - timedelta(days=HAND_ENTRY_GRACE_DAYS)),
    )


# ---------------------------------------------------------------------------
# Transfers that would lose a side (#824 round 2, item 1)
# ---------------------------------------------------------------------------


def one_sided_transfer_refusal(
    *, status: str, schedule_id: uuid.UUID | None, from_account: Account, to_account: Account
) -> str | None:
    """Why an ``expected`` transfer with no schedule between these accounts
    cannot be saved, or None when it can: a bank feed on exactly one of the
    two accounts. Said in the register's Add form words."""
    if status != "expected" or schedule_id is not None:
        return None
    from_fed = from_account.connection_id is not None
    to_fed = to_account.connection_id is not None
    if from_fed == to_fed:
        return None
    fed, unfed = (from_account, to_account) if from_fed else (to_account, from_account)
    # Money leaves the fed account when it is the transfer's from side.
    choice = f"{'Transfer to' if from_fed else 'Transfer from'} {unfed.name}"
    return (
        f"Only {fed.name} has a bank feed, so this can't wait for the bank. When the bank's "
        f"row arrives on {fed.name}, choose “{choice}” as its category."
    )


def refuse_one_sided_transfer(
    *, status: str, schedule_id: uuid.UUID | None, from_account: Account, to_account: Account
) -> None:
    """Refuse (``LedgerError``: 422 over REST, a tool error over MCP) the
    expected transfer that would lose a side: no schedule, and a bank feed on
    exactly one of its accounts. The matcher would settle it against that
    account's one-sided bank row and the other account would never get its
    side. Schedule instances are not this rule's (decision 65 covers them)."""
    from purser.ledger.errors import LedgerError

    refusal = one_sided_transfer_refusal(
        status=status, schedule_id=schedule_id, from_account=from_account, to_account=to_account
    )
    if refusal is not None:
        raise LedgerError(refusal)


# ---------------------------------------------------------------------------
# A settled hand entry gives the bank row its category (#824 round 2, item 2)
# ---------------------------------------------------------------------------


def _flat_category(tx: Transaction) -> tuple[Posting, Posting] | None:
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
    chose (their recategorization, an earlier hand entry, or a person's
    choice on the pending row it posted from), rather than one a rule, payee
    memory or the AI classifier set, or none at all.

    Read from the row's own history, newest first: a ``transaction.categorize``
    audit is automation (source rule, deterministic or ai) unless its source
    is a hand entry or a person (``PERSON_SOURCES``); a person's
    ``transaction.update`` of the pending row in place, or a person's
    correction (``transaction.correct``) whose replacement is this row,
    counts when it changed the category leg — a description edit does not,
    and the walk goes on to the row the correction replaced. With no record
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

    legs = _flat_category(row)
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
            if _posting_accounts(change.get("before")) != _posting_accounts(after):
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


def take_entry_category(
    session: Session, *, entry: Transaction, bank_row: Transaction, match: "Match"
) -> Transaction | None:
    """The bank row ``entry`` just settled against takes the entry's category
    (decision 177): a flat hand entry names the category of this very
    transaction, so a rule's, payee memory's or the AI classifier's answer on
    the bank row is replaced, and an uncategorized one filled. A category a
    person or an agent chose on the bank row stays
    (``category_chosen_by_person``). The bank row keeps its amount, date,
    payee and description — posted is truth — except that a bank row with no
    payee takes the entry's.

    Through the ledger's own recategorization: a pending row is edited in
    place, a posted one corrected by reversal and replacement (the match
    stays on the corrected original, the matcher's bank row, as it does for
    every correction, §5). Audited ``transaction.categorize`` with the
    entry's author as the actor and ``source`` ``hand_entry`` naming the
    entry, which is the category's provenance. Returns the row that carries
    the category now, or None when nothing changed: not a hand entry, not a
    flat entry and bank row, or a person's. When the bank row already
    carries the category (automation chose the same one), nothing in the
    ledger changes, and the audit row alone records the provenance
    (``provenance_only``), so the category counts as the person's.

    Nothing here moves a real account's balance: only the category leg
    changes (and, on a posted row, the reversal pair nets to zero on the
    real account while the replacement carries the same amount)."""
    from purser import audit
    from purser import ledger as ledger_service
    from purser.categorize import UNCATEGORIZED_PATHS
    from purser.core import ledger as core

    if not entered_by_hand(entry):
        return None
    entry_legs = _flat_category(entry)
    if entry_legs is None:
        return None  # a split or a transfer entry settles as before
    entry_real, entry_category = entry_legs
    category = entry_category.account
    if category.path in UNCATEGORIZED_PATHS:
        return None
    if bank_row.status == "posted" and session.scalar(
        select(Transaction.id).where(Transaction.reverses_id == bank_row.id).limit(1)
    ):
        # A corrected original (a proposal decided after the categorize pass
        # corrected its row, #824 round 3): the match stays on it, and the
        # chain's current row carries the bank line and takes the category.
        from purser import lineage

        head = session.get(Transaction, lineage.current_rows(session, [bank_row.id])[bank_row.id])
        if head is None or head.id == bank_row.id:
            return None
        bank_row = head
    if bank_row.status not in ("pending", "posted") or bank_row.superseded_by is not None:
        return None
    bank_legs = _flat_category(bank_row)
    if bank_legs is None:
        return None  # a transfer, a split, a trade's cash: not a category to move
    real, bank_category = bank_legs
    if real.account_id != entry_real.account_id or real.account.closed_at is not None:
        return None
    if real.currency.strip() != category.currency.strip():
        return None
    if category_chosen_by_person(session, bank_row):
        return None
    token = _author(session, entry)
    origin = core.Origin(entry.origin)
    provenance: dict[str, Any] = {
        "source": SOURCE_HAND_ENTRY,
        "hand_entry_id": str(entry.id),
        "match_id": str(match.id),
        "reason": f"settled against the hand entry {entry.id}",
    }
    chosen = _pending_choice(session, bank_row)
    if chosen is not None:
        # A person's choice on the pending this row posted from is theirs
        # for this row too: it wins over the entry's, and the row records it
        # as the person's, by the person.
        pending, decided = chosen
        pending_legs = _flat_category(pending)
        assert pending_legs is not None  # _category_choice read a category leg
        category = pending_legs[1].account
        if decided.actor_token_id is not None:
            token = session.get(ApiToken, decided.actor_token_id)
        if token is not None:
            from purser.ledger.tx_create import _actor_origin

            origin = _actor_origin(token)
        provenance = {
            "source": SOURCE_PERSON,
            "pending_id": str(pending.id),
            "hand_entry_id": str(entry.id),
            "match_id": str(match.id),
            "reason": f"the category chosen on the pending row {pending.id}",
        }
        if real.currency.strip() != category.currency.strip():
            return None
    payee = None
    if bank_row.payee_id is None and entry.payee is not None:
        payee = entry.payee.name
    if bank_category.account_id == category.id and payee is None:
        # The row already carries the person's category, by automation's
        # hand: no ledger write, but the choice is recorded as theirs (#824
        # round 4). Without this record the row's latest categorization
        # stays automation's, and a rule's apply-history would replace it.
        audit.record(
            session,
            actor_token_id=token.id if token is not None else None,
            action="transaction.categorize",
            entity_type="transaction",
            entity_id=bank_row.id,
            before={"category": category.path},
            after={"category": category.path, "provenance_only": True, **provenance},
        )
        return None
    if bank_row.status == "posted":
        specs = core.expand_flat(
            account_id=real.account_id,
            category_id=category.id,
            amount=core.quantize(Decimal(real.amount)),
            currency=real.currency.strip(),
        )
        return ledger_service.reverse_and_replace_with_specs(
            session,
            tx=bank_row,
            token=token,
            replacement_specs=specs,
            payee_name=payee,
            origin=origin,
            action="transaction.categorize",
            audit_extra={**provenance, "category": category.path},
        )
    ledger_service.lock_rows(session, [bank_row])
    before = {
        "category": bank_category.account.path,
        **({"payee": None} if payee is not None else {}),
    }
    bank_category.account = category  # relationship, not FK (expire_on_commit=False)
    if payee is not None:
        bank_row.payee = ledger_service.resolve_payee(session, payee)
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id if token is not None else None,
        action="transaction.categorize",
        entity_type="transaction",
        entity_id=bank_row.id,
        before=before,
        after={
            "category": category.path,
            **({"payee": payee} if payee is not None else {}),
            **provenance,
        },
    )
    return bank_row
