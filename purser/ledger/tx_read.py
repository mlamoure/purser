"""Transaction reads: one by id, and the register search."""

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date as date_type
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    LargeBinary,
    Select,
    String,
    and_,
    any_,
    bindparam,
    cast,
    false,
    func,
    not_,
    or_,
    select,
    text,
    true,
    type_coerce,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session, aliased, selectinload

from purser import balances, clock, crypto, hand_entries
from purser.core import search_query
from purser.db import id_in, id_not_in
from purser.ledger.accounts import BALANCE_ADJUSTMENTS_PATH, CATEGORY_TYPES, resolve_account
from purser.ledger.errors import HistoryPageNotFull, LedgerError, NotFoundError, check_path
from purser.ledger.payees import displayed_names, named_payees
from purser.ledger.reporting import PostingAccountFilters, category_legs, within_balance
from purser.ledger.tx_sort import RegisterOrder, SortDirection, SortKey, register_order
from purser.lineage import chain_head_clause
from purser.models import Account, ClearedMark, Payee, Posting, Transaction, TransactionMemo

if TYPE_CHECKING:
    from purser import merges
    from purser.ledger.register import Activity
    from purser.search.textcache import SearchText


# ---------------------------------------------------------------------------
# Transactions — read
# ---------------------------------------------------------------------------

# What a register row needs loaded. The q path applies it to the returned page
# only: materializing these for every row of the narrowed set, not the Fernet
# decrypt, was the measured cost of search (#141).
_EAGER = (
    selectinload(Transaction.postings).selectinload(Posting.account),
    selectinload(Transaction.payee).selectinload(Payee.alias_target),
)
# Rows per fetch of the q path's (id, text) probe.
_PROBE_BATCH = 2000
_UUID_ARRAY = ARRAY(PG_UUID(as_uuid=True))


def get_transaction(session: Session, tx_id: uuid.UUID) -> Transaction:
    tx = session.execute(
        select(Transaction)
        .options(
            selectinload(Transaction.postings),
            selectinload(Transaction.payee).selectinload(Payee.alias_target),
        )
        .where(Transaction.id == tx_id)
    ).scalar_one_or_none()
    if tx is None:
        raise NotFoundError(f"transaction {tx_id} not found")
    return tx


@dataclass(frozen=True)
class _Selected:
    """The rows a register filter selects, but for its text clauses, which
    SQL cannot match: the caller does, with ``store`` when it is ready."""

    stmt: Select[Transaction]
    text: tuple[search_query.Text, ...]
    store: "SearchText | None"
    perspective: Account | None
    history: Any = None


def _selected(
    session: Session,
    *,
    account_ref: str | None = None,
    category_subtree: str | None = None,
    payee: str | None = None,
    tag: str | None = None,
    untagged: bool = False,
    q: str | None = None,
    start: date_type | None = None,
    end: date_type | None = None,
    statuses: list[str] | None = None,
    needs_review: bool | None = None,
    include_voided: bool = False,
    posting_accounts: PostingAccountFilters | None = None,
    today: date_type | None = None,
    snapshot_read: bool = False,
    text_store: SearchText | None = None,
    activity: Activity | None = None,
) -> _Selected | None:
    """The one reading of the register's filters: the list and the totals of
    a selection (#1590) both build on it. None selects nothing."""
    today = today if today is not None else clock.ledger_today()
    all_activity = activity is None and set(statuses or ()) == {"pending", "posted", UNMATCHED}
    query = None
    if q is not None:
        try:
            query = search_query.parse(q)
        except search_query.QueryError as exc:
            raise LedgerError(str(exc)) from None
        if query.never:
            return None
        if query.statuses is not None:
            wanted = set(statuses) & query.statuses if statuses else query.statuses
            if not wanted:
                return None
            statuses = sorted(wanted)
        start = _later(start, query.start)
        end = _earlier(end, query.end)
        if query.needs_review is not None:
            if needs_review is not None and needs_review != query.needs_review:
                return None
            needs_review = query.needs_review

    perspective: Account | None = None
    if activity is not None:
        perspective = activity.account
    elif account_ref is not None:
        perspective = resolve_account(session, account_ref)
    history = None
    if activity is None:
        live: Any = _status_clause(session, statuses, perspective, today=today)
    else:
        history = activity_history_clause(session, perspective, today)
        live = history
        if activity.section != "history":
            expected = Transaction.date <= activity.end if activity.days else false()
            ahead = and_(
                ~history,
                _status_clause(session, [UPCOMING], perspective, today=today),
                or_(Transaction.status != "expected", expected),
            )
            live = ahead if activity.section == "ahead" else or_(history, ahead)
        if statuses:
            live = and_(live, _status_clause(session, statuses, perspective, today=today))
    if include_voided:
        # A pending a person voided is a void row: listed with the voided
        # rows, so it can be seen and restored (decision 174).
        from purser.voids import voided_clause

        voids = and_(Transaction.status == "void", voided_clause())
        if activity is not None and activity.section == "ahead":
            voids = and_(voids, Transaction.date > today)
        elif activity is not None:
            assert history is not None
            history = or_(history, and_(voids, Transaction.date <= today))
        if activity is not None and activity.section == "history":
            voids = and_(voids, Transaction.date <= today)
        live = or_(live, voids)
    stmt: Select[Transaction] = select(Transaction).where(live)
    if activity is not None and activity.section == "ahead":
        # Upcoming consists of expected rows and recorded future rows.
        # Give the planner the indexed bounds before the clearing predicates.
        future = Transaction.date > today
        stmt = stmt.where(
            or_(future, Transaction.status == "expected") if activity.days else future
        )
    if all_activity:
        stmt = stmt.where(Transaction.date <= today)

    # Corrections form a chain original <- reversal <- replacement via
    # reverses_id; only the chain head (nothing points at it) is current.
    # NOT EXISTS, an index probe per row (lineage.chain_head_clause): a NOT
    # IN hashed every reverses_id of the ledger on each read (#1433).
    stmt = stmt.where(
        chain_head_clause(),
        Transaction.superseded_by.is_(None),
        Transaction.is_reversal.is_(False),
    )
    if not include_voided:
        from purser.voids import voided_clause

        # A voided pending is a void row, which status already decides.
        stmt = stmt.where(or_(Transaction.status == "void", ~voided_clause()))

    if perspective is not None:
        stmt = stmt.where(
            Transaction.id.in_(
                select(Posting.transaction_id).where(Posting.account_id == perspective.id)
            )
        )
    if posting_accounts is not None and posting_accounts.active:
        # A Spending drill selects the rows that carry the report's category
        # legs. The general Account filter still means any posting on that account.
        from_where, params = category_legs(
            subtree=check_path(category_subtree) if category_subtree is not None else None,
            start=start,
            end=end,
            expense_only=category_subtree is None,
            account_filters=posting_accounts,
        )
        stmt = stmt.where(
            Transaction.id.in_(text(f"SELECT t.id {from_where}").bindparams(**params))
        )
    elif category_subtree is not None:
        stmt = stmt.where(
            Transaction.id.in_(
                select(Posting.transaction_id)
                .join(Account, Account.id == Posting.account_id)
                .where(
                    text("accounts.path <@ CAST(:subtree AS ltree)").bindparams(
                        subtree=check_path(category_subtree)
                    )
                )
            )
        )
    if payee is not None:
        named = named_payees(payee).with_only_columns(func.coalesce(Payee.merged_into_id, Payee.id))
        group = select(Payee.id).where(func.coalesce(Payee.merged_into_id, Payee.id).in_(named))
        stmt = stmt.where(Transaction.payee_id.in_(group))
    if tag is not None or untagged:
        from purser import tags

        # Which of a row's postings the tag has to cover: those a report by
        # tag counts under the category, so its figure and this list agree.
        legs: Any = None
        if category_subtree is not None:
            legs = text("accounts.path <@ CAST(:tagged_in AS ltree)").bindparams(
                tagged_in=category_subtree
            )
        elif posting_accounts is not None and posting_accounts.active:
            legs = Account.type == "category_expense"
        if legs is not None and not within_balance(category_subtree):
            # Never spending (decision 182), so in no figure by tag either.
            legs = and_(
                legs,
                text("NOT accounts.path <@ CAST(:balance AS ltree)").bindparams(
                    balance=BALANCE_ADJUSTMENTS_PATH
                ),
            )
        if (wanted_tag := tags.find(session, tag)) is not None:
            stmt = stmt.where(
                tags.tagged_clause([wanted_tag.id])
                if legs is None
                else tags.leg_clause(wanted_tag.id, legs)
            )
        if untagged:
            own_leg = Account.id.is_not_distinct_from(Transaction.split_account_id)
            stmt = stmt.where(tags.leg_clause(None, ~own_leg if legs is None else legs))
    if start is not None:
        stmt = stmt.where(Transaction.date >= start)
    if end is not None:
        stmt = stmt.where(Transaction.date <= end)
    if needs_review is not None:
        # ONE predicate serves the register filter, the per-row needs_review
        # flag, the counts and the review batch — a view over the registers,
        # not a second row source (#248, decision 141). Its exact complement
        # is needs_review=false.
        from purser.review import flagged_rows, needs_review_clause

        if perspective is not None:
            # A register's rows all have a posting on its account (above), so
            # the set is built for that account alone, once, before the count
            # and the page read it (#1433).
            flagged_ids = list(session.scalars(flagged_rows(account_id=perspective.id)))
            stmt = stmt.where(
                id_in(Transaction.id, flagged_ids)
                if needs_review
                else id_not_in(Transaction.id, flagged_ids)
            )
        else:
            flagged = needs_review_clause()
            stmt = stmt.where(flagged if needs_review else not_(flagged))

    store = None
    if query is not None:
        from purser.search import textcache

        store = text_store if snapshot_read else textcache.ready()
        stmt = _structured(session, stmt, query, perspective, store)
    return _Selected(stmt, query.text if query is not None else (), store, perspective, history)


def search_transactions(
    session: Session,
    *,
    account_ref: str | None = None,
    category_subtree: str | None = None,
    payee: str | None = None,
    tag: str | None = None,
    untagged: bool = False,
    q: str | None = None,
    start: date_type | None = None,
    end: date_type | None = None,
    statuses: list[str] | None = None,
    needs_review: bool | None = None,
    include_voided: bool = False,
    posting_accounts: PostingAccountFilters | None = None,
    limit: int | None = 50,
    offset: int = 0,
    today: date_type | None = None,
    snapshot_read: bool = False,
    text_store: SearchText | None = None,
    with_total: bool = True,
    sort: SortKey = "date",
    direction: SortDirection = "desc",
    after: balances.RegisterPosition | None = None,
    activity: Activity | None = None,
    history_probe: bool = False,
) -> tuple[list[Transaction], int | None]:
    """Flat view: reversal chains collapsed, void hidden, and the zero head
    of a live void hidden too (it moves nothing, decision 174) unless
    ``include_voided``.

    ``q`` is the search grammar (``core.search_query``, decision 135): its
    structured clauses AND with the explicit parameters in SQL, and its text
    clauses are matched against the decrypted payee, description and memos —
    in memory when the search text cache is ready, row by row otherwise.

    ``after`` keeps only the rows that follow that place in the register's
    order (#1434): the rows an offset would have to read and drop are never
    read. A total then counts the rows that follow.

    ``sort`` and ``direction`` order the rows (``tx_sort``); which rows are
    selected, their total and each row's stored balance do not change. A place
    is one in the default order, so ``after`` is refused under any other."""
    today = today if today is not None else clock.ledger_today()
    if after is not None and (sort, direction) != ("date", "desc"):
        raise LedgerError(
            "after pages the default order only (sort=date, direction=desc); "
            "use offset with another sort"
        )

    def select_rows(view: Activity | None) -> _Selected | None:
        return _selected(
            session,
            account_ref=account_ref,
            category_subtree=category_subtree,
            payee=payee,
            tag=tag,
            untagged=untagged,
            q=q,
            start=start,
            end=end,
            statuses=statuses,
            needs_review=needs_review,
            include_voided=include_voided,
            posting_accounts=posting_accounts,
            today=today,
            snapshot_read=snapshot_read,
            text_store=text_store,
            activity=view,
        )

    if history_probe and activity is not None:
        # A full page including its lookahead fits entirely in history. Use
        # the indexed date order without sorting the union into two blocks.
        history_rows, history_total = _search_page(
            session,
            select_rows(replace(activity, section="history")),
            limit=limit,
            offset=offset,
            with_total=with_total,
            order=RegisterOrder("date", "asc"),
            require_full=True,
        )
        if not with_total:
            return history_rows, None
        _, ahead_total = _search_page(
            session,
            select_rows(replace(activity, section="ahead")),
            limit=0,
            offset=0,
            with_total=True,
            order=RegisterOrder("date", "desc"),
        )
        assert history_total is not None and ahead_total is not None
        return history_rows, history_total + ahead_total

    selected = select_rows(activity)
    if selected is None:
        return [], 0
    history = None
    if activity is not None and activity.section is None and sort == "date":
        history = func.coalesce(selected.history, false())
    ahead = activity is not None and activity.section == "ahead" and sort == "date"
    order = register_order(
        session, sort, "desc" if ahead else direction, perspective=selected.perspective, today=today
    )
    return _search_page(
        session,
        selected,
        limit=limit,
        offset=offset,
        with_total=with_total,
        order=order,
        history=history,
        after=after,
    )


def _search_page(
    session: Session,
    selected: _Selected | None,
    *,
    limit: int | None,
    offset: int,
    with_total: bool,
    order: RegisterOrder,
    history: Any = None,
    after: balances.RegisterPosition | None = None,
    require_full: bool = False,
) -> tuple[list[Transaction], int | None]:
    if selected is None:
        if require_full:
            raise HistoryPageNotFull()
        return [], 0
    stmt, store = selected.stmt, selected.store
    if after is not None:
        follows = balances.after_position(Transaction, after)
        if history is not None and after.in_history is not None:
            follows = and_(history, follows) if after.in_history else or_(history, follows)
        stmt = stmt.where(follows)

    # The balance total order (decision 37), newest first — from the same
    # place the stored running sum takes it, so page order and the Balance
    # column can never disagree. id is the final tiebreak: created_at is
    # transaction_timestamp, identical across an import batch.
    ordered = order.apply(stmt, Transaction, history=history)

    if selected.text:
        # Descriptions, memos and payee names are encrypted (decision 36):
        # SQL cannot match them.
        if store is not None:
            # Cache first: the in-memory text gives the matching ids (or,
            # with only exclusions, the ids to leave out); SQL keeps every
            # other filter, the order, the exact total and the page.
            ids, excluded = store.match(session, selected.text)
            if ids is not None:
                return _page_of(session, stmt, ids, limit, offset, order, history=history)
            stmt = _without(stmt, excluded)
            ordered = order.apply(stmt, Transaction, history=history)
        else:
            # Cold path, until the cache is built (and in processes that
            # never build one), in two phases (#141): stream the narrowed,
            # ordered set's text, match it, then load the page's rows.
            return _cold_page(session, ordered, selected.text, limit, offset)

    page_ids = None
    if not order.is_default and limit != 0:
        # Sort the ids first. The history probe can miss before counting or
        # loading the full rows the mixed read would have to fetch again.
        page_ids = session.scalars(
            ordered.with_only_columns(Transaction.id).limit(limit).offset(offset)
        ).all()
        if require_full and len(page_ids) != limit:
            raise HistoryPageNotFull()

    # ``with_total=False`` (a register page that does not show the count,
    # #1434) skips the COUNT: on a 50,000-row account it was most of the read.
    total = (
        session.execute(
            select(func.count()).select_from(stmt.order_by(None).subquery())
        ).scalar_one()
        if with_total
        else None
    )
    if limit == 0:
        return [], total
    if page_ids is not None:
        return _load_page(session, page_ids), total
    rows = session.execute(ordered.options(*_EAGER).limit(limit).offset(offset)).scalars().all()
    return list(rows), total


# Status filter values that are not stored statuses (§5, decision 225).
#
# ``hand_entered``: the expected rows no schedule made, entered by a person or
# an agent and waiting for the bank's row to settle them
# (``purser.hand_entries``). A manual import's uncleared rows are expected
# rows too, but nobody entered them by hand; the copy an undone match leaves
# of a hand entry keeps its origin, author and creation time, so it is one
# again (the copy of any other row is origin system, and is not).
HAND_ENTERED = "hand_entered"
# ``unmatched``: the register's Unmatched view, actual entries still waiting
# for the bank's row (``UNMATCHED_KINDS``).
UNMATCHED = "unmatched"
# ``upcoming``: the register's Upcoming view, plans: every open expected row
# that is not an actual hand entry (schedule occurrences, a file import's
# uncleared rows, hand entries dated after the ledger day).
UPCOMING = "upcoming"
VIEW_STATUSES = frozenset({HAND_ENTERED, UNMATCHED, UPCOMING})

# Why a row is unmatched, as ``TransactionOut.unmatched`` says it:
# - ``hand_entry``: an actual hand entry, one dated on or before the ledger
#   day (a later one is a plan, ``upcoming``);
# - ``transfer_side``: a pending transfer a person or an agent made whose
#   side on a bank-fed account no bank row backs yet
#   (``transfers.waiting_fed_sides``);
# - ``split_entry``: a split with a waiting entry, an ``[Account]`` line on a
#   bank-fed account that its own bank row has not settled
#   (``merges.is_waiting``).
UNMATCHED_HAND_ENTRY = "hand_entry"
UNMATCHED_TRANSFER_SIDE = "transfer_side"
UNMATCHED_SPLIT_ENTRY = "split_entry"
UNMATCHED_KINDS = (UNMATCHED_HAND_ENTRY, UNMATCHED_TRANSFER_SIDE, UNMATCHED_SPLIT_ENTRY)


def _actual_hand_entry_clause(today: date_type) -> Any:
    """SQL: a hand entry dated on or before the ledger day."""
    # Pending transfers already have their own per-account waiting test.
    # Treating the whole transfer as a hand entry would list its cleared side.
    flat_on_feed = (
        select(
            and_(func.count(Posting.id) == 1, func.bool_or(hand_entries.sends_own_rows_clause()))
        )
        .join(Account, Account.id == Posting.account_id)
        .where(Posting.transaction_id == Transaction.id, Account.is_virtual.is_(False))
        .correlate(Transaction)
        .scalar_subquery()
    )
    return and_(
        hand_entries.hand_entry_clause(),
        Transaction.date <= today,
        or_(Transaction.status == "expected", flat_on_feed),
    )


def _register_account(perspective: Account | None) -> Account | None:
    """A category or an unscoped read asks about every account."""
    return None if perspective is None or perspective.is_virtual else perspective


def activity_history_clause(session: Session, perspective: Account | None, today: date_type) -> Any:
    """The transaction selection the register has always shown through today."""
    return and_(
        Transaction.date <= today,
        _status_clause(session, ["pending", "posted", UNMATCHED], perspective, today=today),
    )


def _status_clause(
    session: Session, statuses: list[str] | None, perspective: Account | None, *, today: date_type
) -> Any:
    """The stored statuses and views of the register, before pagination."""
    wanted = set(statuses or ["pending", "posted"])
    stored = wanted - VIEW_STATUSES
    clauses: list[Any] = [Transaction.status.in_(sorted(stored))]
    if "expected" not in stored:
        if HAND_ENTERED in wanted:
            clauses.append(hand_entries.hand_entry_clause())
        elif UNMATCHED in wanted and {"pending", "posted"} <= stored:
            # The pending hand entries are listed already: what the actual
            # hand entries add is the open ones (#1434). Without both stored
            # statuses the waiting set below lists every actual hand entry.
            clauses.append(and_(hand_entries.open_hand_entry_clause(), Transaction.date <= today))
            # And the rows a file left uncleared where no bank row can come.
            from purser import clearing

            left = clearing.uncleared_in_file(session, today, _register_account(perspective))
            if left:
                clauses.append(id_in(Transaction.id, left))
        if UPCOMING in wanted:
            clauses.append(
                and_(
                    Transaction.status == "expected",
                    Transaction.superseded_by.is_(None),
                    not_(_actual_hand_entry_clause(today)),
                )
            )
    if UPCOMING in wanted:
        clauses.append(
            and_(Transaction.status.in_(("pending", "posted")), Transaction.date > today)
        )
    if UNMATCHED in wanted and not {"pending", "posted"} <= stored:
        from purser import clearing
        from purser.feed.snapshot import register_basis

        account = _register_account(perspective)
        scope = (
            [account]
            if account is not None
            else list(
                session.scalars(
                    select(Account).where(
                        clearing.keeps_marks_clause(), Account.closed_at.is_(None)
                    )
                )
            )
        )
        marking = [a for a in scope if clearing.keeps_marks(a)]
        sides = clearing.balance_sides(session, marking, today)
        waiting, _ = register_waiting(session, today, account)
        pending_accounts = {
            account_id for (_, account_id), side in sides.items() if side.mark.status == "pending"
        }
        bases = {
            a.id: register_basis(session, a, today, sides)
            for a in marking
            if a.id in pending_accounts
        }
        waiting.update(
            row_id
            for (row_id, account_id), side in sides.items()
            if side.in_not_cleared(bases.get(account_id, "pending_inclusive"))
        )
        if waiting:
            clauses.append(id_in(Transaction.id, waiting))
    return clauses[0] if len(clauses) == 1 else or_(*clauses)


def register_waiting(
    session: Session, today: date_type, account: Account | None
) -> tuple[set[uuid.UUID], dict[uuid.UUID, Decimal]]:
    """The rows Not cleared lists as waiting, and the signed totals of the
    waiting split legs on them.

    A side a person marked cleared (DESIGN §5.21) is left out: it is in the
    cleared balance. It still waits for its bank row, as ``unmatched_kinds``,
    the late rows and matching say."""
    from purser import clearing, merges, transfers

    account_id = account.id if account is not None else None
    fed_sides = transfers.waiting_fed_sides(session, account_id=account_id)
    entries = [
        entry
        for entry in merges.waiting_entries(
            session, account_ids=None if account_id is None else [account_id]
        )
        if entry.head.date <= today
    ]
    marked = clearing.marked_sides(session, {*fed_sides, *(e.head.id for e in entries)})
    waiting = {
        row_id
        for row_id, sides in fed_sides.items()
        if any((row_id, side) not in marked for side in sides)
    }
    split_legs: dict[uuid.UUID, Decimal] = defaultdict(Decimal)
    for entry in entries:
        if (entry.head.id, entry.account.id) not in marked:
            split_legs[entry.head.id] += entry.leg
    waiting.update(split_legs)
    # Such a pending row has one real account, so any mark is on its side. One
    # still ``expected`` counts nowhere, so its mark is not read.
    marked_flat_row = and_(
        Transaction.status == "pending",
        select(ClearedMark.account_id)
        .where(ClearedMark.stable_id == Transaction.stable_id)
        .correlate(Transaction)
        .exists(),
    )
    stmt = select(Transaction.id).where(
        Transaction.date <= today,
        or_(
            and_(_actual_hand_entry_clause(today), ~marked_flat_row),
            id_in(Transaction.id, waiting),
        ),
    )
    if account is not None:
        stmt = stmt.where(
            Transaction.id.in_(
                select(Posting.transaction_id).where(Posting.account_id == account.id)
            )
        )
    return set(session.scalars(stmt)), split_legs


def unmatched_kinds(
    session: Session,
    rows: list[Transaction],
    account_id: uuid.UUID | None,
    *,
    today: date_type | None = None,
    page: "merges.PageReads | None" = None,
) -> dict[uuid.UUID, str]:
    """``{row id: why it is unmatched}`` (``UNMATCHED_KINDS``) for the
    ``rows`` of one page that ``status=unmatched`` selects, seen from
    ``account_id``'s register (None: from any account). The filter's own
    tests, run on the page's rows only: nothing is read for a page with no
    hand-made pending transfer on a fed account and no split of a person's
    or an agent's with a line still on one."""
    from purser import merges, transfers

    today = today if today is not None else clock.ledger_today()
    kinds: dict[uuid.UUID, str] = {
        t.id: UNMATCHED_HAND_ENTRY
        for t in rows
        if hand_entries.is_hand_entry(t)
        and t.date <= today
        and (
            t.status == "expected"
            # In an account's own register, that account's feed.
            or any(
                hand_entries.sends_own_rows(p.account)
                for p in t.postings
                if account_id is None or p.account_id == account_id
            )
        )
    }
    for transfer_id in transfers.waiting_fed_sides(session, account_id=account_id, rows=rows):
        kinds[transfer_id] = UNMATCHED_TRANSFER_SIDE

    def may_wait(leg: Posting, split: Transaction) -> bool:
        """A leg still on a fed account the split's line books to (a settled
        entry's leg left its account for the clearing account), never on a
        loan or property (decision 406: nothing waits there)."""
        return (
            leg.account_id != split.split_account_id
            and merges.feed_connected(leg.account)
            and hand_entries.sends_own_rows(leg.account)
            and (account_id is None or leg.account_id == account_id)
        )

    splits = [
        t
        for t in rows
        if t.split_account_id is not None
        and merges._written_split(t)
        and t.status in ("pending", "posted")
        and t.date <= today
        and t.superseded_by is None
        and any(may_wait(leg, t) for leg in t.postings)
    ]
    if not splits:
        return kinds
    # A corrected original is not the split any more: its replacement is.
    corrected = set(
        session.execute(
            select(Transaction.reverses_id).where(
                Transaction.reverses_id.in_([t.id for t in splits])
            )
        ).scalars()
    )
    page = page if page is not None else merges.PageReads(session)
    page.prefetch([t for t in splits if t.id not in corrected])
    for t in splits:
        if t.id in corrected:
            continue
        for entry in page.entries(t):
            if account_id is not None and entry.account.id != account_id:
                continue
            if not merges.feed_connected(entry.account):
                continue
            if merges.is_waiting(entry, page.coverage(entry.account)):
                kinds[t.id] = UNMATCHED_SPLIT_ENTRY
                break
    return kinds


def _later(a: date_type | None, b: date_type | None) -> date_type | None:
    return b if a is None else a if b is None else max(a, b)


def _earlier(a: date_type | None, b: date_type | None) -> date_type | None:
    return b if a is None else a if b is None else min(a, b)


def _contains(column: Any, value: str) -> Any:
    """A case-insensitive substring test on a plaintext column."""
    escaped = value.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return func.lower(column).like(f"%{escaped}%", escape="\\")


def _amount_conditions(query: search_query.Query, signed_amount: Any) -> list[Any]:
    conditions: list[Any] = []
    magnitude = func.abs(signed_amount)
    for bounds in query.amounts:
        if bounds.minimum is not None:
            conditions.append(
                magnitude > bounds.minimum if bounds.min_exclusive else magnitude >= bounds.minimum
            )
        if bounds.maximum is not None:
            conditions.append(
                magnitude < bounds.maximum if bounds.max_exclusive else magnitude <= bounds.maximum
            )
    if query.direction == "debit":
        conditions.append(signed_amount < Decimal(0))
    elif query.direction == "credit":
        conditions.append(signed_amount > Decimal(0))
    return conditions


def _structured(
    session: Session,
    stmt: Select[Transaction],
    query: search_query.Query,
    perspective: Account | None,
    store: Any,
) -> Select[Transaction]:
    """The query's clauses SQL can answer: payee references, account,
    category and tag names, amounts and direction."""
    for ref, negated in query.payee_refs:
        payee_id = _payee_for_ref(session, ref, store)
        # A withheld corrected label is the survivor's reference on every row that shows it.
        referenced = session.get(Payee, payee_id)
        by_ref = Transaction.payee_id == payee_id
        if (
            referenced is not None
            and referenced.display_name is not None
            and referenced.merged_into_id is None
        ):
            by_ref = or_(
                by_ref,
                Transaction.payee_id.in_(select(Payee.id).where(Payee.merged_into_id == payee_id)),
            )
        stmt = stmt.where(or_(Transaction.payee_id.is_(None), ~by_ref) if negated else by_ref)
    for name, negated in query.accounts:
        named = select(Account.id).where(
            ~Account.is_virtual,
            or_(_contains(Account.name, name), _contains(cast(Account.path, String), name)),
        )
        rows = Transaction.id.in_(
            select(Posting.transaction_id).where(Posting.account_id.in_(named))
        )
        stmt = stmt.where(not_(rows) if negated else rows)
    for name, negated in query.categories:
        # A category whose name or path contains it, and its subtree.
        root = aliased(Account)
        roots = select(root.path).where(
            root.type.in_(CATEGORY_TYPES),
            or_(_contains(root.name, name), _contains(cast(root.path, String), name)),
        )
        member = aliased(Account)
        under = select(member.id).where(
            member.type.in_(CATEGORY_TYPES),
            member.path.op("<@")(func.any(func.array(roots.scalar_subquery()))),
        )
        rows = Transaction.id.in_(
            select(Posting.transaction_id).where(Posting.account_id.in_(under))
        )
        stmt = stmt.where(not_(rows) if negated else rows)
    for name, negated in query.tags:
        from purser import tags

        tagged = tags.tagged_clause(tags.named(session, name))
        stmt = stmt.where(not_(tagged) if negated else tagged)
    if query.amounts or query.direction is not None:
        if perspective is not None and not perspective.is_virtual:
            # Use the same net movement the register displays. Each settled
            # split line now posts to clearing, leaving its bank row here.
            matching = (
                select(Posting.transaction_id)
                .where(Posting.account_id == perspective.id)
                .group_by(Posting.transaction_id)
                .having(*_amount_conditions(query, func.sum(Posting.amount)))
            )
        else:
            # Without a real account, one leg must satisfy all clauses: a
            # split's own leg, or any real leg (a transfer has one each way).
            leg, leg_account, owner = aliased(Posting), aliased(Account), aliased(Transaction)
            matching = (
                select(leg.transaction_id)
                .join(leg_account, leg_account.id == leg.account_id)
                .join(owner, owner.id == leg.transaction_id)
                .where(
                    ~leg_account.is_virtual,
                    or_(owner.split_account_id.is_(None), leg.account_id == owner.split_account_id),
                    *_amount_conditions(query, leg.amount),
                )
            )
        stmt = stmt.where(Transaction.id.in_(matching))
    return stmt


def _payee_for_ref(session: Session, ref: str, store: Any) -> uuid.UUID:
    """The payee a ``py_`` reference names (decision 91): from the search
    cache when it is ready, else by computing every payee's reference."""
    found: uuid.UUID | None = store.payee_for_ref(session, ref) if store is not None else None
    if found is None and store is None:
        for (payee_id,) in session.execute(select(Payee.id)):
            if crypto.payee_ref(payee_id) == ref:
                found = payee_id
                break
    if found is None:
        raise LedgerError(f"unknown payee reference {ref}")
    return found


def _without(stmt: Select[Transaction], excluded: list[uuid.UUID]) -> Select[Transaction]:
    if not excluded:
        return stmt
    return stmt.where(
        ~(Transaction.id == any_(bindparam("search_excluded", excluded, type_=_UUID_ARRAY)))
    )


def _cold_page(
    session: Session,
    ordered: Select[Transaction],
    clauses: tuple[search_query.Text, ...],
    limit: int | None,
    offset: int,
) -> tuple[list[Transaction], int]:
    """Decrypt-and-filter in two phases: the ids of the narrowed, ordered set
    whose text matches (``_cold_ids``), then full rows for the page alone."""
    hits = _cold_ids(session, ordered, clauses)
    stop = None if limit is None else offset + limit
    return _load_page(session, hits[offset:stop]), len(hits)


def _cold_ids(
    session: Session, stmt: Select[Transaction], clauses: tuple[search_query.Text, ...]
) -> list[uuid.UUID]:
    """Stream (id, description, payee, memos) of ``stmt``'s rows, in its
    order, and keep the ids of those whose folded text satisfies every clause
    (``search_query.text_matches``, the semantics the cache's scan equals).
    Fields no clause reads are not fetched."""
    fields = {c.field for c in clauses}
    want_payee = bool(fields & {"any", "payee"})
    want_memo = bool(fields & {"any", "memo"})
    columns: list[Any] = [Transaction.id, Transaction.description, Transaction.payee_id]
    if want_memo:
        # Raw ciphertext (the column's own type would decrypt every one):
        # decrypted below, for the rows the narrowing kept.
        memo_enc = type_coerce(Posting.__table__.c.memo_enc, LargeBinary)
        columns.append(
            select(func.array_agg(memo_enc))
            .where(Posting.__table__.c.transaction_id == Transaction.id, memo_enc.is_not(None))
            .scalar_subquery()
        )
        # The row's own memo (decision 413), kept by its public identity.
        row_memo_enc = type_coerce(TransactionMemo.__table__.c.memo_enc, LargeBinary)
        columns.append(
            select(row_memo_enc)
            .where(TransactionMemo.__table__.c.stable_id == Transaction.stable_id)
            .scalar_subquery()
        )
    payee_names = (
        {pid: search_query.fold(name) for pid, name in session.execute(displayed_names())}
        if want_payee
        else {}
    )

    hits = []
    probe = stmt.with_only_columns(*columns).execution_options(yield_per=_PROBE_BATCH)
    for row in session.execute(probe):
        memos = (
            [search_query.fold(crypto.decrypt(m)) for m in (*(row[3] or ()), row[4]) if m]
            if want_memo
            else []
        )
        if search_query.text_matches(
            clauses,
            payee=payee_names.get(row[2], ""),
            description=search_query.fold(row[1]) if row[1] else "",
            memos=memos,
        ):
            hits.append(row[0])
    return hits


def _load_page(session: Session, page_ids: Sequence[uuid.UUID]) -> list[Transaction]:
    """The page's rows, loaded in full, in the order of ``page_ids``."""
    if not page_ids:
        return []
    loaded = session.execute(
        select(Transaction).options(*_EAGER).where(Transaction.id.in_(page_ids))
    ).scalars()
    by_id = {t.id: t for t in loaded}
    return [by_id[i] for i in page_ids]


def _page_of(
    session: Session,
    stmt: Select[Transaction],
    ids: list[uuid.UUID],
    limit: int | None,
    offset: int,
    order: RegisterOrder,
    *,
    history: Any = None,
) -> tuple[list[Transaction], int]:
    """One page of ``stmt`` restricted to ``ids``, in ``order``, with
    the exact total: one id query with a window count, then full rows for
    the page alone (as the two-phase path loads them)."""
    if not ids:
        return [], 0
    # Each matched id is looked up by primary key (a LATERAL with LIMIT 1,
    # which the planner cannot flatten into a join it would answer by
    # hashing the whole table): "id = ANY(ids)" walked the date index
    # backwards hoping the LIMIT stops early, and a plain join to
    # unnest(ids) hashed every transaction; both cost 100-200 ms at 200k
    # rows for a few thousand matches, this costs about 10.
    matched_ids = (
        func.unnest(bindparam("search_ids", ids, type_=_UUID_ARRAY))
        .table_valued("id")
        .render_derived(name="search_ids")
    )
    columns = (
        Transaction.id,
        Transaction.date,
        Transaction.created_at,
        Transaction.payee_id,
        Transaction.split_account_id,
    )
    hit = (
        stmt.where(Transaction.id == matched_ids.c.id)
        .with_only_columns(
            *columns,
            *([history.label("in_history")] if history is not None else []),
        )
        .limit(1)
        .lateral("hit")
    )
    matched = select(hit.c.id).select_from(matched_ids).join(hit, true())
    page = session.execute(
        order.apply(
            matched.add_columns(func.count().over().label("total")),
            hit.c,
            history=hit.c.in_history if history is not None else None,
        )
        .limit(limit)
        .offset(offset)
    ).all()
    if not page:
        total = 0
        if offset or limit == 0:
            total = session.execute(
                select(func.count()).select_from(matched.subquery())
            ).scalar_one()
        return [], total
    return _load_page(session, [row.id for row in page]), page[0].total


def did_you_mean(
    session: Session, q: str, *, snapshot_read: bool = False, text_store: SearchText | None = None
) -> str | None:
    """For a search of one word that is found nowhere (the caller checks
    that it answered nothing): the query with that word replaced by the
    vocabulary word one edit away found in the most rows. Only from the
    search text cache; the search itself stays exact (decision 135)."""
    from purser.search import textcache

    store = text_store if snapshot_read else textcache.ready()
    if store is None:
        return None
    try:
        query = search_query.parse(q)
    except search_query.QueryError:
        return None
    if len(query.text) != 1:
        return None
    (clause,) = query.text
    if (
        clause.negated
        or clause.fuzzy
        or " " in clause.text
        or not search_query.MIN_FUZZY <= len(clause.text) <= search_query.MAX_FUZZY
        or not search_query.is_word(clause.text)
        or not clause.raw
        or clause.raw not in q
    ):
        return None
    suggestion = store.suggest(session, clause)
    return None if suggestion is None else q.replace(clause.raw, suggestion, 1)
