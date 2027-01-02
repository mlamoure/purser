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
row is. One on an account no bank feeds, or on a loan or property, is never
late, whichever way it was entered: no bank row has to come, so the entry is
the record (decisions 461 and 469).
A varying occurrence uses the last day of its matching window.
``is_late`` handles that window when supplied. ``late_clause`` is the SQL rule
for rows without a varying window. A late row is one of two things in Needs attention
(#1188, decision 232, ``purser.expected``): an entry entered after the fact
(``waits_for_the_bank``) is an Unmatched entry, every other late row a Late
bill.

**Settled.** When a flat manual transaction settles against a bank row, the bank row
takes the entry's category (``replacement.take``, decision 177): the person
named this very transaction. A schedule's flat occurrence passes its category
the same way (decision 189): the schedule is their standing instruction. A
category a person or an agent already chose on the bank row stays. Undoing
the match gives the bank row back the category and the payee it had before
(``replacement.undo``), each unless a person or an agent chose it.

**Transfers.** ``refuse_one_sided_transfer`` keeps out the expected transfer
that would lose a side: with a bank feed on one account only, the matcher
settles the entry against that account's one-sided row and the other account
never gets its side. Such a transfer is recorded pending instead (decision
223): it counts on both accounts at once, and the fed account's bank row
joins it by the waiting-side rule (decision 196).
"""

import uuid
from collections.abc import Collection, Iterator
from datetime import date as date_type
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, Date, Select, and_, cast, delete, func, not_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, selectinload

from purser import appsettings, audit, clock
from purser.db import id_in
from purser.models import Account, ApiToken, AuditLog, CategoryChoice, Posting, Transaction

if TYPE_CHECKING:
    from purser.models import Match
    from purser.schedule_timing import Window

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


def open_hand_entry_clause() -> ColumnElement[bool]:
    """``hand_entry_clause`` for the expected rows alone. Without the pending
    rows' count of real accounts, which the planner prices per row even where
    no row can reach it: a register's count took four times as long (#1434)."""
    return and_(
        Transaction.status == "expected",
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


def _no_bank_row_comes(tx: Transaction) -> bool:
    """A manual entry or an entered occurrence where no bank
    feed sends a row for it (``sends_own_rows``): the entry is the record
    (decisions 461 and 469). A split is on the account it splits; a transfer
    is on both of its accounts."""
    return (entered_by_hand(tx) or tx.entry_terms is not None) and not any(
        sends_own_rows(p.account)
        for p in tx.postings
        if tx.split_account_id is None or p.account_id == tx.split_account_id
    )


def _no_bank_row_comes_clause() -> ColumnElement[bool]:
    """``_no_bank_row_comes`` as a WHERE clause on ``Transaction``."""
    fed = (
        select(Posting.id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Posting.transaction_id == Transaction.id,
            sends_own_rows_clause(),
            or_(
                Transaction.split_account_id.is_(None),
                Posting.account_id == Transaction.split_account_id,
            ),
        )
        .correlate(Transaction)
        .exists()
    )
    manual = and_(Transaction.schedule_id.is_(None), Transaction.origin.in_(HAND_ENTRY_ORIGINS))
    return and_(or_(manual, Transaction.entry_terms.is_not(None)), ~fed)


def is_late(tx: Transaction, today: date_type, *, window: "Window | None" = None) -> bool:
    """Whether an open expected row is late on ``today``: a manual transaction
    entered after the fact once its date is more than the grace further
    back, any other row from the day after its date. One no bank row can come
    for is never late (``_no_bank_row_comes``). Whether a proposal holds it
    is the caller's question. A varying occurrence uses the last day of its
    matching window."""
    if _no_bank_row_comes(tx):
        return False
    if window is not None:
        return today > window.through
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
    return and_(
        or_(
            and_(not_(waits), Transaction.date < today),
            and_(waits, Transaction.date < today - timedelta(days=grace_days())),
        ),
        ~_no_bank_row_comes_clause(),
    )


# ---------------------------------------------------------------------------
# Transfers that would lose a side (#824 round 2, item 1)
# ---------------------------------------------------------------------------


def sends_own_rows(account: Account) -> bool:
    """Whether something on ``account`` waits for that account's own bank
    row: it has a feed and is not a loan or property, whose register follows
    the balance its feed reports (decisions 190 and 406). A transfer's side
    there never waits, as on an account with no feed (#1299): the other
    account's bank row is the whole transfer. A split entry, a manual
    transaction and an entered occurrence there never wait either (decision
    469). A lender's row of exactly that amount still settles any of them."""
    from purser import assets

    return account.connection_id is not None and account.type not in assets.VALUE_CHANGE_TYPES


def sends_own_rows_clause() -> ColumnElement[bool]:
    """``sends_own_rows`` as a WHERE clause on ``Account``."""
    from purser import assets

    return and_(
        Account.connection_id.is_not(None), Account.type.not_in(sorted(assets.VALUE_CHANGE_TYPES))
    )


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
        f"Only {fed.name}'s bank sends a transaction for this transfer, so this can't wait for the "
        f"bank. Record it as pending: it counts on both accounts now, and the bank's transaction "
        f"on {fed.name} joins it when it arrives."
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


# Edits of a row's own fields by a person or an agent. One that changed the
# category leg, or named the category the row had (``category_selected``),
# chose the category; any other says nothing about it. A correction
# (``_SAYS_SELECTED``) records either answer; one without it may have been a
# confirmation, so it is read as the person's choice.
_EDITS_IN_PLACE = ("transaction.update", "transaction.unsplit", "transfer.convert")
_EDITS_BY_REPLACEMENT = (
    "transaction.correct",
    "transaction.historical_correction",
    "transaction.unsplit",
    "transfer.convert",
)
_SAYS_SELECTED = ("transaction.correct", "transaction.historical_correction")
# Writes that give an earlier row back, and name it.
_GIVES_BACK = ("transaction.undo_historical_correction", "match.unmatch")


def _posting_accounts(shape: dict[str, Any] | None) -> set[str]:
    return {p["account_id"] for p in (shape or {}).get("postings") or []}


def category_chosen_by_person(session: Session, row: Transaction) -> bool:
    """Whether the category ``row`` carries now is one a person or an agent
    chose (their recategorization, an earlier manual transaction, or a person's
    choice on the pending row it posted from), rather than one a rule, payee
    memory or the AI classifier set, or none at all.

    A choice recorded for the transaction decides first, while its category is
    the row's (``current_choice``): it stands whatever was undone, corrected or
    pruned since. Without one the row's own history is read, newest first: a
    ``transaction.categorize`` audit is automation (source rule, deterministic
    or ai) unless its source is a manual transaction or a person
    (``PERSON_SOURCES``); an edit (``_EDITS_IN_PLACE`` of this row,
    ``_EDITS_BY_REPLACEMENT`` that wrote it) is a person's choice when it
    changed the category leg, or named the category the row already had: a
    confirmation. Nothing else chooses a
    category: any other row a write left (an undone edit, a restored void, an
    unlinked original's clone) has the category of an earlier row of its bank
    line, so the walk goes on to the nearest earlier row with that category
    (#1592). With no record left (the audit retention pruned it) a row an
    automated writer made (origin ``rule``) is automation and any other row
    keeps its category: changing a person's choice is the one wrong answer."""
    return _category_choice(session, row)[0] is not None


def is_categorized(row: Transaction) -> bool:
    """Whether ``row`` is a flat row with a category of its own: the rows
    ``_category_choices`` reads."""
    from purser.categorize import UNCATEGORIZED_PATHS

    legs = flat_category(row)
    return legs is not None and legs[1].account.path not in UNCATEGORIZED_PATHS


def current_choice() -> Select[datetime]:
    """SQL: when a person or an agent chose the category the enclosing query's
    ``transactions`` row has now (#1611); no row when none is recorded, or the
    row's category is another one since. THE one reading of
    ``category_choices``: every reader takes ``.exists()`` or the time."""
    return (
        select(CategoryChoice.chosen_at)
        .where(
            CategoryChoice.stable_id == Transaction.stable_id,
            select(Posting.id)
            .where(
                Posting.transaction_id == Transaction.id,
                Posting.account_id == CategoryChoice.category_id,
            )
            .correlate(Transaction, CategoryChoice)
            .exists(),
        )
        .correlate(Transaction)
    )


def chosen_ids(session: Session, rows: Collection[Transaction]) -> set[uuid.UUID]:
    """The ``rows`` whose category is a recorded choice (``current_choice``)."""
    if not rows:
        return set()
    return set(
        session.scalars(
            select(Transaction.id).where(
                id_in(Transaction.id, [row.id for row in rows]), current_choice().exists()
            )
        )
    )


def keep_choice(session: Session, row: Transaction, category: Account) -> None:
    """``category`` is the one a person or an agent chose for ``row``: the
    latest choice replaces an earlier one, and choosing Uncategorized takes it
    back. The caller audits the change that carries it."""
    _keep_choices(session, {row.stable_id: category})


def _keep_choices(session: Session, chosen: dict[uuid.UUID, Account]) -> None:
    from purser.categorize import UNCATEGORIZED_PATHS

    kept = {key: c.id for key, c in chosen.items() if c.path not in UNCATEGORIZED_PATHS}
    if dropped := chosen.keys() - kept.keys():
        session.execute(delete(CategoryChoice).where(id_in(CategoryChoice.stable_id, dropped)))
    if not kept:
        return
    stmt = pg_insert(CategoryChoice).values(
        [{"stable_id": key, "category_id": category_id} for key, category_id in kept.items()]
    )
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[CategoryChoice.stable_id],
            set_={"category_id": stmt.excluded.category_id, "chosen_at": func.now()},
        )
    )


def confirm_choices(
    session: Session,
    rows: Collection[Transaction],
    *,
    token: ApiToken,
    suggestion_id: uuid.UUID | None = None,
) -> None:
    """A person or an agent named the category each of ``rows`` already has:
    recorded as their choice, with an audit row, and the ledger row is left as
    it is (#1611). The caller holds the rows' locks. Nothing is written for an
    uncategorized row or a choice already recorded."""
    already = chosen_ids(session, rows)
    confirmed = {
        row: legs[1].account
        for row in rows
        if row.id not in already
        and is_categorized(row)
        and (legs := flat_category(row)) is not None
    }
    _keep_choices(session, {row.stable_id: category for row, category in confirmed.items()})
    for row, category in confirmed.items():
        audit.record(
            session,
            actor_token_id=token.id,
            action="transaction.categorize",
            entity_type="transaction",
            entity_id=row.id,
            before={"category": category.path},
            after={
                "category": category.path,
                "provenance_only": True,
                "source": SOURCE_PERSON,
                **({"suggestion_id": str(suggestion_id)} if suggestion_id else {}),
            },
        )


def forget_choices(session: Session, stable_ids: Collection[uuid.UUID]) -> None:
    """After a guarded purge: the choices no surviving row carries go with the
    rows, as their memos do (``memos.forget``)."""
    session.execute(
        delete(CategoryChoice).where(
            id_in(CategoryChoice.stable_id, set(stable_ids)),
            ~select(Transaction.id)
            .where(Transaction.stable_id == CategoryChoice.stable_id)
            .exists(),
        )
    )


def _category_choice(session: Session, row: Transaction) -> tuple[str | None, AuditLog | None]:
    """:func:`_category_choices` for one row."""
    return _category_choices(session, [row])[row.id]


def _category_choices(
    session: Session, rows: Collection[Transaction]
) -> dict[uuid.UUID, tuple[str | None, AuditLog | None]]:
    """``category_chosen_by_person``'s reading of each row, with what decided
    it: the kind — ``hand_entry``, ``person`` (a recorded choice, or an audit
    shows a person's or an agent's), ``kept`` (no record left, and the row is
    no rule's), or None (automation, or no category) — and the deciding audit
    entry, None when it was pruned. The rows' bank lines are walked back
    together, a fixed number of reads per hop."""
    out: dict[uuid.UUID, tuple[str | None, AuditLog | None]] = {}
    origins: dict[uuid.UUID, str] = {}
    category: dict[uuid.UUID, uuid.UUID] = {}
    for row in rows:
        legs = flat_category(row)
        if legs is None or not is_categorized(row):
            out[row.id] = (None, None)
        else:
            origins[row.id] = row.origin
            category[row.id] = legs[1].account_id
    out.update(_recorded_choices(session, origins))
    current = {row_id: row_id for row_id in origins if row_id not in out}
    # The rows on the walk that have the category in question: the only ones
    # whose history says how it was chosen.
    has_it = set(current)
    for _hop in range(64):  # a bank line is a handful of rows long
        if not current:
            break
        records = _choice_records(session, set(current.values()))
        for row_id, now in list(current.items()):
            decided = _read_choice(records[now]) if row_id in has_it else None
            if decided is not None:
                out[row_id] = decided
                del current[row_id]
        step = _previous_rows(session, set(current.values()), records)
        current = {row_id: step[now] for row_id, now in current.items() if now in step}
        if not current:
            break
        earlier = {
            tx.id: tx
            for tx in session.scalars(
                select(Transaction)
                .options(selectinload(Transaction.postings).selectinload(Posting.account))
                .where(id_in(Transaction.id, set(current.values())))
            )
        }
        has_it = set()
        for row_id, now in current.items():
            legs = flat_category(earlier[now]) if now in earlier else None
            if legs is not None and legs[1].account_id == category[row_id]:
                has_it.add(row_id)
    for row_id, origin in origins.items():
        out.setdefault(row_id, ("kept", None) if origin != "rule" else (None, None))
    return out


def _recorded_choices(
    session: Session, ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, tuple[str | None, AuditLog | None]]:
    """The rows of ``ids`` with a recorded choice (``current_choice``), with
    the audit entry written with it: on any revision of the transaction, since
    an Undo steps past the one it was made on. The two share the writing
    transaction's time."""
    if not ids:
        return {}
    chosen = {
        row_id: (stable_id, at)
        for row_id, stable_id, at in session.execute(
            select(Transaction.id, Transaction.stable_id, current_choice().scalar_subquery()).where(
                id_in(Transaction.id, ids), current_choice().exists()
            )
        )
    }
    if not chosen:
        return {}
    times = dict(chosen.values())
    revisions = dict(
        session.execute(
            select(Transaction.id, Transaction.stable_id).where(id_in(Transaction.stable_id, times))
        ).all()
    )
    records = _choice_records(session, revisions, at=set(times.values()))
    entries: dict[uuid.UUID, AuditLog] = {}
    for revision, stable_id in revisions.items():
        decided = _read_choice([e for e in records[revision] if e.at == times[stable_id]])
        if decided is not None and decided[0] == SOURCE_PERSON:
            entries[stable_id] = decided[1]
    return {
        row_id: (SOURCE_PERSON, entries.get(stable_id))
        for row_id, (stable_id, _at) in chosen.items()
    }


def _choice_records(
    session: Session,
    ids: Collection[uuid.UUID],
    *,
    also: Collection[str] = (),
    at: Collection[datetime] | None = None,
) -> dict[uuid.UUID, list[AuditLog]]:
    """``{row: the audits that may show who chose its category}``, latest
    first: those on the row, and the ones that wrote it as a replacement.
    ``also``: further actions to read. ``at``: only those written then."""
    on_row = ("transaction.categorize", *_EDITS_IN_PLACE, *also)
    wrote_row = ("transaction.categorize", *_EDITS_BY_REPLACEMENT, *_GIVES_BACK, *also)
    out: dict[uuid.UUID, list[AuditLog]] = {row_id: [] for row_id in ids}
    if not out:
        return out
    for entry in session.execute(
        select(AuditLog)
        .where(
            or_(
                and_(
                    # What every writer of these actions records, and what the
                    # index on (entity_type, entity_id) needs.
                    AuditLog.entity_type == "transaction",
                    id_in(AuditLog.entity_id, ids),
                    AuditLog.action.in_(on_row),
                ),
                and_(id_in(AuditLog.replacement_id, ids), AuditLog.action.in_(wrote_row)),
            ),
            *([AuditLog.at.in_(at)] if at is not None else []),
        )
        .order_by(*audit.latest_first())
    ).scalars():
        about = {
            # One that wrote a replacement says nothing of the row it replaced.
            entry.entity_id if entry.action in on_row and not entry.replacement_id else None,
            entry.replacement_id if entry.action in wrote_row else None,
        }
        for row_id in about:
            if row_id in out:
                out[row_id].append(entry)
    return out


def _read_choice(entries: list[AuditLog]) -> tuple[str | None, AuditLog] | None:
    """What one row's ``_choice_records`` decide, or None: the category was
    already there when the row was written."""
    for entry in entries:
        if entry.action in _GIVES_BACK:
            continue
        change = entry.before_after or {}
        after = change.get("after") or {}
        if entry.action == "transaction.categorize":
            if str(after.get("category") or "").startswith("["):
                continue  # it made a transfer of the row, not this category
            source = after.get("source")
            return str(source) if source in PERSON_SOURCES else None, entry
        if (
            after.get("category_selected", entry.action in _SAYS_SELECTED)
            or after.get("source") == SOURCE_PERSON
            or _posting_accounts(change.get("before")) != _posting_accounts(after)
        ):
            return SOURCE_PERSON, entry
    return None


def _previous_rows(
    session: Session, ids: Collection[uuid.UUID], records: dict[uuid.UUID, list[AuditLog]]
) -> dict[uuid.UUID, uuid.UUID]:
    """One step back from each of ``ids``: to the row an undone edit or an
    undone match gave back, else along the bank line."""
    from purser import lineage

    step: dict[uuid.UUID, uuid.UUID] = {}
    for row_id in ids:
        for entry in records.get(row_id, []):
            change = entry.before_after or {}
            if entry.action == "match.unmatch":
                step[row_id] = uuid.UUID(change["before"]["expected_id"])
            elif entry.action == "transaction.undo_historical_correction":
                original = change["after"].get("original_id")
                if original is not None:  # undone before it was recorded
                    step[row_id] = uuid.UUID(original)
    return {**lineage.previous_rows(session, set(ids) - step.keys()), **step}


def line_history(
    session: Session,
    row: Transaction,
    *,
    also: Collection[str] = (),
    until: uuid.UUID | None = None,
) -> Iterator[AuditLog]:
    """The ``_choice_records`` of ``row`` and then of each earlier row of its
    bank line, newest first, walked back as ``_category_choices`` walks: past
    an undone edit to the row it gave back, so that edit is not in it.
    ``until``: the earliest row to read."""
    current = row.id
    for _hop in range(64):  # a bank line is a handful of rows long
        records = _choice_records(session, {current}, also=also)
        yield from records[current]
        if current == until:
            return
        step = _previous_rows(session, {current}, records)
        if current not in step:
            return
        current = step[current]


def recorded_sources(session: Session, rows: Collection[Transaction]) -> dict[uuid.UUID, str]:
    """``{row: the source recorded with the choice of its category}``, for
    the rows that have one: ``category_source`` without the readings no
    record states (a reviewed edit of a posted row, a row with no record). A
    choice of its own record (``current_choice``) is a person's."""
    out = dict.fromkeys(chosen_ids(session, rows), SOURCE_PERSON)
    for row_id, (_kind, entry) in _category_choices(session, rows).items():
        source = (((entry.before_after if entry else None) or {}).get("after") or {}).get("source")
        if source:
            out[row_id] = str(source)
    return out


def set_by_automation(session: Session, rows: Collection[Transaction]) -> set[uuid.UUID]:
    """The ``rows`` whose category a record shows a rule, payee memory or the
    AI gave: what a rule's apply-history may replace (decision 46)."""
    return {
        row_id
        for row_id, (kind, entry) in _category_choices(session, rows).items()
        if kind is None and entry is not None
    }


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
    """Whether a person or an agent chose the payee ``row`` carries now, on
    the row or on an earlier one of its bank line (the pending it posted
    from), whoever chose its category."""
    return any(
        ((entry.before_after or {}).get("after") or {}).get("payee_selected")
        for entry in line_history(session, row)
    )


def _pending_choices(
    session: Session, rows: Collection[Transaction]
) -> dict[uuid.UUID, tuple[Transaction, AuditLog]]:
    """The pending each of ``rows`` posted from, for those where a person (or
    an agent) chose that pending's category — and the audit that shows it. The
    bank posts a pending as a new row (decision 69), so a person's choice on
    the pending is their choice for the posted row too (#824 round 3). Only a
    recorded choice counts: a pending's category with no record left may be
    the feed's own."""
    from purser import lineage

    if not rows:
        return {}
    ancestry = lineage.ancestry(session, [row.id for row in rows])
    earlier_ids = {tx_id for ids in ancestry.values() for tx_id in ids}
    if not earlier_ids:
        return {}
    earlier = {
        tx.id: tx
        for tx in session.scalars(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(
                id_in(Transaction.id, earlier_ids),
                # Not a correction's original: that is no earlier sighting.
                Transaction.status == "void",
                Transaction.superseded_by.is_not(None),
            )
        )
    }
    pendings = {}
    for row_id, ids in ancestry.items():
        pending = next((earlier[tx_id] for tx_id in ids if tx_id in earlier), None)
        if pending is not None:
            pendings[row_id] = pending
    choices = _category_choices(session, pendings.values())
    out = {}
    for row_id, pending in pendings.items():
        kind, entry = choices[pending.id]
        if kind == SOURCE_PERSON and entry is not None:
            out[row_id] = (pending, entry)
    return out


def _author(session: Session, entry: Transaction) -> ApiToken | None:
    return session.get(ApiToken, entry.created_by) if entry.created_by is not None else None


def gives_categorization(entry: Transaction) -> bool:
    """Whether a bank row that settles ``entry`` can take anything from it:
    not from an import's uncleared row."""
    return entered_by_hand(entry) or entry.schedule_id is not None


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

    if not gives_categorization(entry):
        return None
    if entered_by_hand(entry):
        return (
            {
                "source": SOURCE_HAND_ENTRY,
                "hand_entry_id": str(entry.id),
                "match_id": str(match.id),
                "reason": f"matched to the manual transaction {entry.id}",
            },
            _author(session, entry),
            core.Origin(entry.origin),
        )
    schedule = session.get(Schedule, entry.schedule_id) if entry.entry_terms is None else None
    name = schedule.name if schedule is not None else entry.description or str(entry.schedule_id)
    token = session.get(ApiToken, match.decided_by) if match.decided_by is not None else None
    return (
        {
            "source": SOURCE_SCHEDULE,
            "schedule_id": str(entry.schedule_id),
            "occurrence_id": str(entry.id),
            "match_id": str(match.id),
            "reason": f"matched to the {entry.date.isoformat()} occurrence of the schedule {name}",
        },
        token,
        _actor_origin(token),
    )
