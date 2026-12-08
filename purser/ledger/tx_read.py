"""Transaction reads: one by id, and the register search."""

import uuid
from datetime import date as date_type
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    LargeBinary,
    Select,
    String,
    and_,
    any_,
    bindparam,
    cast,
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
from purser.core import ledger as core
from purser.core import search_query
from purser.ledger.accounts import CATEGORY_TYPES, resolve_account
from purser.ledger.errors import LedgerError, NotFoundError, check_path
from purser.ledger.reporting import PostingAccountFilters, category_legs
from purser.models import Account, Payee, Posting, Transaction

# ---------------------------------------------------------------------------
# Transactions — read
# ---------------------------------------------------------------------------

# What a register row needs loaded. The q path applies it to the returned page
# only: materializing these for every row of the narrowed set, not the Fernet
# decrypt, was the measured cost of search (#141).
_EAGER = (
    selectinload(Transaction.postings).selectinload(Posting.account),
    selectinload(Transaction.payee),
)
# Rows per fetch of the q path's (id, text) probe.
_PROBE_BATCH = 2000
_UUID_ARRAY = ARRAY(PG_UUID(as_uuid=True))


def get_transaction(session: Session, tx_id: uuid.UUID) -> Transaction:
    tx = session.execute(
        select(Transaction)
        .options(selectinload(Transaction.postings), selectinload(Transaction.payee))
        .where(Transaction.id == tx_id)
    ).scalar_one_or_none()
    if tx is None:
        raise NotFoundError(f"transaction {tx_id} not found")
    return tx


def search_transactions(
    session: Session,
    *,
    account_ref: str | None = None,
    category_subtree: str | None = None,
    payee: str | None = None,
    q: str | None = None,
    start: date_type | None = None,
    end: date_type | None = None,
    statuses: list[str] | None = None,
    include_collapsed: bool = False,
    needs_review: bool | None = None,
    include_voided: bool = False,
    posting_accounts: PostingAccountFilters | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[Transaction], int]:
    """Flat view by default: reversal chains collapsed, void hidden, and the
    zero head of a live void hidden too (it moves nothing, decision 174)
    unless ``include_voided`` (``include_collapsed`` shows every row).

    ``q`` is the search grammar (``core.search_query``, decision 135): its
    structured clauses AND with the explicit parameters in SQL, and its text
    clauses are matched against the decrypted payee, description and memos —
    in memory when the search text cache is ready, row by row otherwise."""
    query = None
    if q is not None:
        try:
            query = search_query.parse(q)
        except search_query.QueryError as exc:
            raise LedgerError(str(exc)) from None
        if query.never:
            return [], 0
        if query.statuses is not None:
            wanted = set(statuses) & query.statuses if statuses else query.statuses
            if not wanted:
                return [], 0
            statuses = sorted(wanted)
        start = _later(start, query.start)
        end = _earlier(end, query.end)
        if query.needs_review is not None:
            if needs_review is not None and needs_review != query.needs_review:
                return [], 0
            needs_review = query.needs_review

    perspective: Account | None = None
    if account_ref is not None:
        perspective = resolve_account(session, account_ref)
    live: Any = _status_clause(session, statuses, perspective)
    if include_voided:
        # A pending a person voided is a void row: listed with the voided
        # rows, so it can be seen and restored (decision 174).
        from purser.voids import voided_clause

        live = or_(live, and_(Transaction.status == "void", voided_clause()))
    stmt: Select[Transaction] = select(Transaction).where(live)

    if not include_collapsed:
        # Corrections form a chain original <- reversal <- replacement via
        # reverses_id; only the chain head (nothing points at it) is current.
        reversed_ids = select(Transaction.reverses_id).where(Transaction.reverses_id.is_not(None))
        stmt = stmt.where(Transaction.id.not_in(reversed_ids))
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
        # Equality on the blind index (payees.name is encrypted, #137).
        bidx = crypto.blind_index(core.normalize_payee(payee))
        stmt = stmt.where(Transaction.payee_id.in_(select(Payee.id).where(Payee.name_bidx == bidx)))
    if start is not None:
        stmt = stmt.where(Transaction.date >= start)
    if end is not None:
        stmt = stmt.where(Transaction.date <= end)
    if needs_review is not None:
        # ONE predicate serves the register filter, the per-row needs_review
        # flag, the counts and the review batch — a view over the registers,
        # not a second row source (#248, decision 141). Its exact complement
        # is needs_review=false, so with include_collapsed the superseded rows
        # of a correction chain land there, never in true.
        from purser.review import needs_review_clause

        flagged = needs_review_clause()
        stmt = stmt.where(flagged if needs_review else not_(flagged))

    store = None
    if query is not None:
        from purser.search import textcache

        store = textcache.ready()
        stmt = _structured(session, stmt, query, perspective, store)

    # The balance total order (decision 37), newest first — from the same
    # place the stored running sum takes it, so page order and the Balance
    # column can never disagree. id is the final tiebreak: created_at is
    # transaction_timestamp, identical across an import batch.
    ordered = stmt.order_by(*balances.transaction_order_desc(Transaction))

    if query is not None and query.text:
        # Descriptions, memos and payee names are encrypted (decision 36):
        # SQL cannot match them.
        if store is not None:
            # Cache first: the in-memory text gives the matching ids (or,
            # with only exclusions, the ids to leave out); SQL keeps every
            # other filter, the order, the exact total and the page.
            ids, excluded = store.match(session, query.text)
            if ids is not None:
                return _page_of(session, stmt, ids, limit, offset)
            stmt = _without(stmt, excluded)
            ordered = stmt.order_by(*balances.transaction_order_desc(Transaction))
        else:
            # Cold path, until the cache is built (and in processes that
            # never build one), in two phases (#141): stream the narrowed,
            # ordered set's text, match it, then load the page's rows.
            return _cold_page(session, ordered, query.text, limit, offset)

    total = session.execute(
        select(func.count()).select_from(stmt.order_by(None).subquery())
    ).scalar_one()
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


def _actual_hand_entry_clause() -> Any:
    """SQL: a hand entry dated on or before the ledger day."""
    return and_(hand_entries.hand_entry_clause(), Transaction.date <= clock.ledger_today())


def _register_account(perspective: Account | None) -> uuid.UUID | None:
    """The account whose side must be the waiting one: a real account's
    register. A category (or no account) asks about every account."""
    return None if perspective is None or perspective.is_virtual else perspective.id


def _status_clause(
    session: Session, statuses: list[str] | None, perspective: Account | None = None
) -> Any:
    """``statuses`` as a WHERE clause: stored statuses (pending and posted by
    default), plus the view values ``hand_entered``, ``unmatched`` and
    ``upcoming``. ``expected`` already includes every expected row a view
    value names.

    ``unmatched``'s transfers and splits are pending or posted rows, so they
    are resolved to ids only when the request does not list both statuses
    anyway (the register's All activity is pending, posted and unmatched):
    one read of the waiting transfer sides, one of the waiting split
    entries, on ``perspective``'s account when it is a real one."""
    wanted = set(statuses or ["pending", "posted"])
    stored = wanted - VIEW_STATUSES
    clauses: list[Any] = [Transaction.status.in_(sorted(stored))]
    if "expected" not in stored:
        if HAND_ENTERED in wanted:
            clauses.append(hand_entries.hand_entry_clause())
        elif UNMATCHED in wanted:
            clauses.append(_actual_hand_entry_clause())
        if UPCOMING in wanted:
            clauses.append(
                and_(
                    Transaction.status == "expected",
                    Transaction.superseded_by.is_(None),
                    not_(_actual_hand_entry_clause()),
                )
            )
    if UNMATCHED in wanted and not {"pending", "posted"} <= stored:
        waiting = _waiting_ids(session, _register_account(perspective))
        if waiting:
            clauses.append(
                Transaction.id == any_(bindparam("unmatched_ids", waiting, type_=_UUID_ARRAY))
            )
    return clauses[0] if len(clauses) == 1 else or_(*clauses)


def _waiting_ids(session: Session, account_id: uuid.UUID | None) -> list[uuid.UUID]:
    """The pending and posted rows that are unmatched, on ``account_id`` or
    on any account: transfers with a waiting fed side, and splits with a
    waiting entry."""
    from purser import merges, transfers

    ids = set(transfers.waiting_fed_sides(session, account_id=account_id))
    ids.update(
        entry.head.id
        for entry in merges.waiting_entries(
            session, account_ids=None if account_id is None else [account_id]
        )
    )
    return sorted(ids)


def unmatched_kinds(
    session: Session, rows: list[Transaction], account_id: uuid.UUID | None
) -> dict[uuid.UUID, str]:
    """``{row id: why it is unmatched}`` (``UNMATCHED_KINDS``) for the
    ``rows`` of one page that ``status=unmatched`` selects, seen from
    ``account_id``'s register (None: from any account). The filter's own
    tests, run on the page's rows only: nothing is read for a page with no
    hand-made pending transfer on a fed account and no split of a person's
    or an agent's with a line still on one."""
    from purser import merges, transfers

    today = clock.ledger_today()
    kinds: dict[uuid.UUID, str] = {
        t.id: UNMATCHED_HAND_ENTRY
        for t in rows
        if hand_entries.is_hand_entry(t) and t.date <= today
    }
    for transfer_id in transfers.waiting_fed_sides(session, account_id=account_id, rows=rows):
        kinds[transfer_id] = UNMATCHED_TRANSFER_SIDE

    def may_wait(leg: Posting, split: Transaction) -> bool:
        """A leg still on a fed account the split's line books to (a settled
        entry's leg left its account for the clearing account)."""
        return (
            leg.account_id != split.split_account_id
            and merges.feed_connected(leg.account)
            and (account_id is None or leg.account_id == account_id)
        )

    splits = [
        t
        for t in rows
        if t.split_account_id is not None
        and t.origin in merges.USER_ORIGINS
        and t.status in ("pending", "posted")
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
    covers: dict[uuid.UUID, merges.Coverage] = {}
    for t in splits:
        if t.id in corrected:
            continue
        for entry in merges.split_entries(session, t):
            if account_id is not None and entry.account.id != account_id:
                continue
            if not merges.feed_connected(entry.account):
                continue
            cover = covers.get(entry.account.id)
            if cover is None:
                cover = covers[entry.account.id] = merges.coverage(session, entry.account)
            if merges.is_waiting(entry, cover):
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
    """The query's clauses SQL can answer: payee references, account and
    category names, amounts and direction."""
    for ref, negated in query.payee_refs:
        payee_id = _payee_for_ref(session, ref, store)
        if negated:
            stmt = stmt.where(or_(Transaction.payee_id.is_(None), Transaction.payee_id != payee_id))
        else:
            stmt = stmt.where(Transaction.payee_id == payee_id)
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
    limit: int,
    offset: int,
) -> tuple[list[Transaction], int]:
    """Decrypt-and-filter in two phases: stream (id, description, payee,
    memos) of the narrowed, ordered set, keep the rows whose folded text
    satisfies every clause (``search_query.text_matches``, the semantics the
    cache's scan equals), then load full rows for the page alone. Fields no
    clause reads are not fetched."""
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
    payee_enc: dict[uuid.UUID, bytes] = {}
    payee_names: dict[uuid.UUID, str] = {}
    if want_payee:
        payee_enc = {
            row[0]: row[1]
            for row in session.execute(
                select(Payee.id, type_coerce(Payee.__table__.c.name_enc, LargeBinary))
            )
        }

    def payee_name(payee_id: uuid.UUID | None) -> str:
        if payee_id is None or payee_id not in payee_enc:
            return ""
        if payee_id not in payee_names:
            enc = payee_enc[payee_id]
            payee_names[payee_id] = search_query.fold(crypto.decrypt(enc)) if enc else ""
        return payee_names[payee_id]

    hits = []
    probe = ordered.with_only_columns(*columns).execution_options(yield_per=_PROBE_BATCH)
    for row in session.execute(probe):
        memos = [search_query.fold(crypto.decrypt(m)) for m in row[3] or ()] if want_memo else []
        if search_query.text_matches(
            clauses,
            payee=payee_name(row[2]) if want_payee else "",
            description=search_query.fold(row[1]) if row[1] else "",
            memos=memos,
        ):
            hits.append(row[0])
    page_ids = hits[offset : offset + limit]
    if not page_ids:
        return [], len(hits)
    loaded = session.execute(
        select(Transaction).options(*_EAGER).where(Transaction.id.in_(page_ids))
    ).scalars()
    by_id = {t.id: t for t in loaded}
    return [by_id[i] for i in page_ids], len(hits)


def _page_of(
    session: Session,
    stmt: Select[Transaction],
    ids: list[uuid.UUID],
    limit: int,
    offset: int,
) -> tuple[list[Transaction], int]:
    """One page of ``stmt`` restricted to ``ids``, in the register order, with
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
    hit = (
        stmt.where(Transaction.id == matched_ids.c.id)
        .with_only_columns(Transaction.id, Transaction.date, Transaction.created_at)
        .limit(1)
        .lateral("hit")
    )
    matched = select(hit.c.id).select_from(matched_ids).join(hit, true())
    page = session.execute(
        matched.add_columns(func.count().over().label("total"))
        .order_by(*balances.transaction_order_desc(hit.c))
        .limit(limit)
        .offset(offset)
    ).all()
    if not page:
        total = 0
        if offset:
            total = session.execute(
                select(func.count()).select_from(matched.subquery())
            ).scalar_one()
        return [], total
    page_ids = [row.id for row in page]
    loaded = session.execute(
        select(Transaction).options(*_EAGER).where(Transaction.id.in_(page_ids))
    ).scalars()
    by_id = {t.id: t for t in loaded}
    return [by_id[i] for i in page_ids], page[0].total


def did_you_mean(session: Session, q: str) -> str | None:
    """For a search of one word that is found nowhere (the caller checks
    that it answered nothing): the query with that word replaced by the
    vocabulary word one edit away found in the most rows. Only from the
    search text cache; the search itself stays exact (decision 135)."""
    from purser.search import textcache

    store = textcache.ready()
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
