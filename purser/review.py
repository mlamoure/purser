"""Transactions that need review (issue #694, DESIGN §4, decision 141).

A row needs review only for a reason, and both reasons are read from the row
itself — nothing is stored about a row, so nothing is carried, inherited or
copied when it is corrected, posted, split or unlinked:

- ``uncategorized`` — a bank-sync row whose category, or a split line of it,
  is ``expenses.uncategorized`` or ``income.uncategorized``. Gated by the
  ``review_uncategorized`` setting (on by default). It clears the moment
  anything categorizes the row: a rule, payee memory, the AI classifier, a
  person or an agent.
- ``reconciliation_adjustment`` — the adjustment a reconcile posted
  (``account_reconciliations.adjustment_tx_id``) while its live row still
  books to ``expenses.reconciliation_adjustments`` and the reconciliation's
  ``adjustment_accepted_at`` is NULL. Always on. Recategorizing or splitting
  it away clears it; otherwise the user accepts it (``reconciliation.
  accept_adjustment``). An asset's value change (``equity.revaluation``,
  decision 113) never books to that category, so it is never flagged.

Only a live chain head is asked: ``pending``/``posted``, unsuperseded, and no
reversal points at it. A schedule instance (``expected``), a corrected row and
its reversal, a merged-away bank row and a void row never need review.

"Bank-sync row" is decision 45's feed-row definition — ``origin='import' AND
source_fetch_id IS NOT NULL`` — applied to the row's LINEAGE, not the head
alone: a person who edits a posted bank row's description writes a correction
whose replacement is ``origin='human'`` with no fetch, and an unlinked
replacement's clone carries neither, yet each is still that bank line with no
category. So the predicate walks back from the head exactly as
``lineage.ancestry`` does — through each correction to the row it replaced,
and from a one-sided row to the void one-sided row it carries on (a pending's
posted successor, an unlinked original's clone; never a merge, an absorb or a
match) — and asks whether any row on the way is a feed row. Rows typed by a
person or written by an agent, QIF/CSV imports and Purser's own entries
(starting balances, true-ups, value changes, merged transfers) have no feed
row in their lineage and are never flagged for a missing category. The same
walk finds a reconciliation adjustment's original row after it was corrected.

That test exists ONCE, as ``flagged_rows()`` (#248's single-predicate rule):
the register's per-row ``needs_review``/``review_reason``,
``GET /transactions?needs_review=``, the search term ``is:needs-review``,
``GET /transactions/review-summary``, ``review_batch``, ``describe``,
``whats_new`` and the digest all evaluate it rather than restating it.
"""

import uuid
from collections.abc import Collection
from datetime import date, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, case, func, literal, select, true
from sqlalchemy.orm import Session, aliased, joinedload, selectinload

from purser.db import id_in
from purser.feed.importer import UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME
from purser.lineage import chain_head_clause
from purser.models import Account, AccountReconciliation, Match, Posting, Transaction
from purser.reconciliation import CATEGORY_PATH as ADJUSTMENT_PATH
from purser.voids import voided_clause

REASON_UNCATEGORIZED = "uncategorized"
REASON_ADJUSTMENT = "reconciliation_adjustment"
REASONS = (REASON_UNCATEGORIZED, REASON_ADJUSTMENT)
UNCATEGORIZED_PATHS = (UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME)
# The search (decision 135) that lists ``uncategorized_other``'s rows: both
# uncategorized categories (the clause matches either), less the rows that
# need review, pending and posted only. The status clause keeps the
# Transactions page's link to the counted rows: its default filter also
# lists hand entries (expected rows), and a search's statuses intersect it.
UNCATEGORIZED_OTHER_QUERY = "category:uncategorized -is:needs-review status:pending,posted"

LIVE_STATUSES = ("pending", "posted")
# A lineage is a handful of rows long; the walk stops here even if a cycle
# could ever be built by hand (lineage._MAX_HOPS).
_MAX_HOPS = 64


def _uncategorized_enabled() -> bool:
    from purser import appsettings

    return bool(appsettings.effective().review_uncategorized)


def attention_cutoff() -> tuple[date, int]:
    from purser import appsettings, clock

    days = appsettings.effective().attention_uncategorized_days
    return clock.ledger_today() - timedelta(days=days), days


def _one_real_leg(tx_id: Any) -> ColumnElement[bool]:
    """SQL: the transaction ``tx_id`` names posts to exactly one real account
    (lineage._one_real_leg): a bank line's row, never a transfer."""
    real = (
        select(func.count(Posting.id))
        .join(Account, Account.id == Posting.account_id)
        .where(Posting.transaction_id == tx_id, Account.is_virtual.is_(False))
        .scalar_subquery()
    )
    return real == 1


def review_rows(
    *,
    ids: Collection[uuid.UUID] | None = None,
    uncategorized: bool | None = None,
    account_id: uuid.UUID | None = None,
) -> Select[uuid.UUID, str | None, bool]:
    """Every row the predicate asks about — a live chain head with a posting
    on an uncategorized category or the reconciliation-adjustment category —
    as ``(transaction id, reason or None, on_uncategorized)``. A row with a
    reason needs review (``flagged_rows``); one with none that is
    ``on_uncategorized`` has no category and needs no review
    (``uncategorized_other``, #796), so one statement can count both.
    ``uncategorized`` overrides the ``review_uncategorized`` setting (None
    reads it); with it off, no row has the uncategorized reason.
    ``account_id`` asks only about the rows with a posting on that account
    (one register's, #1433): a row's answer depends on its own lineage walk
    alone, so it is the same answer the whole ledger's set gives that row.

    Self-contained SQL (its CTEs nest inside whatever statement uses it)."""
    if uncategorized is None:
        uncategorized = _uncategorized_enabled()
    paths = [ADJUSTMENT_PATH, *UNCATEGORIZED_PATHS]
    is_adjustment = Account.path == ADJUSTMENT_PATH
    candidates = (
        select(
            Transaction.id.label("id"),
            func.bool_or(is_adjustment).label("adjustment"),
            func.bool_or(~is_adjustment).label("uncategorized"),
        )
        .join(Posting, Posting.transaction_id == Transaction.id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Transaction.status.in_(LIVE_STATUSES),
            Transaction.superseded_by.is_(None),
            chain_head_clause(),
            # A void's zero head keeps an uncategorized leg at zero when the
            # original had no category; it never needs review (decision 174).
            ~voided_clause(),
            Account.path.in_(paths),
        )
        .group_by(Transaction.id)
    )
    if ids is not None:
        candidates = candidates.where(id_in(Transaction.id, ids))
    if account_id is not None:
        candidates = candidates.where(
            Transaction.id.in_(
                select(Posting.transaction_id).where(Posting.account_id == account_id)
            )
        )
    cand = candidates.cte("review_candidates", nesting=True)

    # The lineage walk, back from each candidate (lineage.ancestry in SQL):
    # a replacement to the row its correction replaced, else a one-sided row
    # to the void one-sided row it carries on — not a matched expected. Each
    # step and each row's facts are LATERAL lookups by key (#1433): a plain
    # join let the planner, which cannot estimate a recursive walk, hash the
    # whole transactions table for a walk of a few hundred rows.
    walk = select(cand.c.id.label("start"), cand.c.id.label("cur"), literal(0).label("depth")).cte(
        "review_lineage", recursive=True, nesting=True
    )
    row, reversal, earlier = aliased(Transaction), aliased(Transaction), aliased(Transaction)
    settled = select(Match.id).where(
        Match.expected_id == earlier.id, Match.posted_id == earlier.superseded_by
    )
    corrected = (
        select(reversal.reverses_id.label("previous"))
        .select_from(row)
        .join(reversal, reversal.id == row.reverses_id)
        .where(row.id == walk.c.cur, reversal.reverses_id.is_not(None))
    )
    unreversed = aliased(Transaction)
    carried_on = (
        select(earlier.id.label("previous"))
        .select_from(row)
        .outerjoin(unreversed, unreversed.id == row.reverses_id)
        .join(earlier, earlier.superseded_by == row.id)
        .where(
            row.id == walk.c.cur,
            unreversed.reverses_id.is_(None),
            earlier.status == "void",
            _one_real_leg(earlier.id),
            _one_real_leg(row.id),
            ~settled.exists(),
        )
    )
    step = corrected.union_all(carried_on).lateral("review_step")
    walk = walk.union_all(
        select(walk.c.start, step.c.previous, walk.c.depth + 1)
        .select_from(walk)
        .join(step, true())
        .where(walk.c.depth < _MAX_HOPS)
    )

    # Per candidate: is any row of its lineage a feed row, and is any the
    # adjustment of a reconciliation nobody accepted?
    feed = aliased(Transaction)
    from_feed = (
        select(and_(feed.origin == "import", feed.source_fetch_id.is_not(None)).label("from_feed"))
        .where(feed.id == walk.c.cur)
        # One row by key; the LIMIT keeps the planner from pulling the
        # lookup up into a hash join over every transaction.
        .limit(1)
        .lateral("review_feed")
    )
    unaccepted = (
        select(AccountReconciliation.id)
        .where(
            AccountReconciliation.adjustment_tx_id == walk.c.cur,
            AccountReconciliation.adjustment_accepted_at.is_(None),
        )
        .exists()
    )
    roots = (
        select(
            walk.c.start.label("id"),
            func.bool_or(from_feed.c.from_feed).label("from_feed"),
            func.bool_or(unaccepted).label("unaccepted"),
        )
        .select_from(walk)
        .join(from_feed, true())
        .group_by(walk.c.start)
        .cte("review_roots", nesting=True)
    )
    whens = [(and_(cand.c.adjustment, roots.c.unaccepted), literal(REASON_ADJUSTMENT))]
    if uncategorized:
        whens.append((and_(cand.c.uncategorized, roots.c.from_feed), literal(REASON_UNCATEGORIZED)))
    reason = case(*whens, else_=None)
    return select(
        cand.c.id.label("id"),
        reason.label("reason"),
        cand.c.uncategorized.label("on_uncategorized"),
    ).join(roots, roots.c.id == cand.c.id)


def flagged_rows(
    *,
    ids: Collection[uuid.UUID] | None = None,
    uncategorized: bool | None = None,
    account_id: uuid.UUID | None = None,
) -> Select[uuid.UUID, str]:
    """THE predicate: ``(transaction id, reason)`` for every row that needs
    review, or for those of ``ids`` that do: the rows of ``review_rows``
    with a reason. ``uncategorized`` overrides the ``review_uncategorized``
    setting (None reads it); ``account_id`` asks only about that account's
    rows (``review_rows``).

    Self-contained SQL (its CTEs nest inside whatever statement uses it), so
    a caller can filter, count or group by it in one statement."""
    rows = review_rows(ids=ids, uncategorized=uncategorized, account_id=account_id).cte(
        "review_flagged", nesting=True
    )
    return select(rows.c.id, rows.c.reason).where(rows.c.reason.is_not(None))


def is_uncategorized_other(rows: Any) -> ColumnElement[bool]:
    """SQL: a row of ``review_rows`` (``rows``, its CTE or subquery) has no
    category and needs no review (#796)."""
    return and_(rows.c.reason.is_(None), rows.c.on_uncategorized)


def needs_review_clause(*, uncategorized: bool | None = None) -> ColumnElement[bool]:
    """SQL: the enclosing query's ``transactions`` row needs review. Its
    exact complement (``~``) is every other row (``?needs_review=false``)."""
    flagged = flagged_rows(uncategorized=uncategorized).subquery("needs_review")
    return Transaction.id.in_(select(flagged.c.id))


def review_reasons(session: Session, tx_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, str]:
    """``{row: reason}`` for the rows of ``tx_ids`` that need review: what
    the register's badge renders, one query per page, from the same predicate
    as the count and ``?needs_review=true`` (#248)."""
    if not tx_ids:
        return {}
    return {
        tx_id: reason
        for tx_id, reason in session.execute(flagged_rows(ids=list(dict.fromkeys(tx_ids)))).all()
    }


def counts(session: Session) -> dict[str, Any]:
    """How many rows need review, and for which reason, and the rows with no
    category that need none (``uncategorized_other``), in one statement."""
    rows = review_rows().subquery("review_rows")
    other = is_uncategorized_other(rows)
    uncategorized, adjustments, other_count, oldest, newest = session.execute(
        select(
            func.count().filter(rows.c.reason == REASON_UNCATEGORIZED),
            func.count().filter(rows.c.reason == REASON_ADJUSTMENT),
            func.count().filter(other),
            func.min(Transaction.date).filter(other),
            func.max(Transaction.date).filter(other),
        )
        .select_from(rows)
        .join(Transaction, Transaction.id == rows.c.id)
    ).one()
    return {
        "total": uncategorized + adjustments,
        REASON_UNCATEGORIZED: uncategorized,
        REASON_ADJUSTMENT: adjustments,
        "uncategorized_other": other_block(other_count, oldest, newest),
    }


def other_block(count: int, oldest: Any, newest: Any) -> dict[str, Any]:
    """``uncategorized_other``'s answer from its count and dates."""
    return {
        "count": int(count),
        "oldest_date": oldest,
        "newest_date": newest,
        "q": UNCATEGORIZED_OTHER_QUERY,
    }


def uncategorized_other(session: Session, *, account_id: uuid.UUID | None = None) -> dict[str, Any]:
    """The rows with no category that do not need review (#796): live chain
    heads with a category or split line on ``expenses.uncategorized`` or
    ``income.uncategorized`` that ``flagged_rows`` does not flag (a QIF, CSV
    or Quicken history, a person's or an agent's row; every such row when
    ``review_uncategorized`` is off). Counted with the oldest and newest
    transaction date and the search that lists them (``q``), so a person can
    see the backlog and open it; decision 141's
    "needs review" is unchanged. ``account_id`` keeps the rows on that
    account."""
    rows = review_rows().subquery("review_rows")
    stmt = (
        select(func.count(), func.min(Transaction.date), func.max(Transaction.date))
        .select_from(rows)
        .join(Transaction, Transaction.id == rows.c.id)
        .where(is_uncategorized_other(rows))
    )
    if account_id is not None:
        stmt = stmt.where(
            Transaction.id.in_(
                select(Posting.transaction_id).where(Posting.account_id == account_id)
            )
        )
    count, oldest, newest = session.execute(stmt).one()
    return other_block(count, oldest, newest)


def headline(block: dict[str, int]) -> str | None:
    """'N transactions need review (X with no category, Y reconciliation
    adjustments)' — the one sentence describe, whats_new and the digest use;
    None when nothing does."""
    total = block.get("total", 0)
    if not total:
        return None
    parts = []
    if block.get(REASON_UNCATEGORIZED):
        parts.append(f"{block[REASON_UNCATEGORIZED]} with no category")
    if block.get(REASON_ADJUSTMENT):
        n = block[REASON_ADJUSTMENT]
        parts.append(f"{n} reconciliation adjustment{'' if n == 1 else 's'}")
    verb = "needs" if total == 1 else "need"
    noun = "transaction" if total == 1 else "transactions"
    return f"{total} {noun} {verb} review ({', '.join(parts)})"


def agent_draft_clause() -> ColumnElement[bool]:
    """SQL: the enclosing query's ``transactions`` row is a pending row an
    API token wrote, unsuperseded: ``agent_pending``, a legacy count kept
    for transition (decision 226), unrelated to the reasons. Nothing records
    an intent to propose, so the row is a pending row like any other: no
    Needs attention type reads this."""
    return and_(
        Transaction.origin == "agent",
        Transaction.status == "pending",
        Transaction.superseded_by.is_(None),
    )


def summary(session: Session, *, account_id: uuid.UUID | None = None) -> dict[str, Any]:
    """Counts and register destinations for the attention panel: global
    totals count each row once; per-account totals count a row on each real
    account it posts to, so they must not be summed. No monetary or merchant
    data — only where to go. ``agent_pending`` (pending rows an API token
    wrote) is a separate legacy count, unrelated to the reasons and to Needs
    attention (decision 226)."""
    flagged = flagged_rows(account_id=account_id).cte("flagged")
    agent_draft = agent_draft_clause()
    if account_id is not None:
        agent_draft &= Transaction.id.in_(
            select(Posting.transaction_id).where(Posting.account_id == account_id)
        )
    is_flagged = flagged.c.id.is_not(None)
    # The totals read every row the predicate asks about, so the rows with
    # no category that need no review (#796) come in the same statement.
    rows = review_rows(account_id=account_id).subquery("review_rows")
    needs = rows.c.reason.is_not(None)
    other = is_uncategorized_other(rows)
    totals = session.execute(
        select(
            func.count().filter(needs),
            func.count().filter(rows.c.reason == REASON_UNCATEGORIZED),
            func.count().filter(rows.c.reason == REASON_ADJUSTMENT),
            func.count().filter(and_(needs, Transaction.status == "pending")),
            func.min(Transaction.date).filter(needs),
            func.count().filter(other),
            func.min(Transaction.date).filter(other),
            func.max(Transaction.date).filter(other),
        )
        .select_from(rows)
        .join(Transaction, Transaction.id == rows.c.id)
    ).one()
    account_counts = (
        select(
            Account.id,
            Account.path,
            Account.name,
            func.count(func.distinct(Transaction.id)).filter(is_flagged),
            func.count(func.distinct(Transaction.id)).filter(
                flagged.c.reason == REASON_UNCATEGORIZED
            ),
            func.count(func.distinct(Transaction.id)).filter(flagged.c.reason == REASON_ADJUSTMENT),
            func.count(func.distinct(Transaction.id)).filter(
                and_(is_flagged, Transaction.status == "pending")
            ),
            func.count(func.distinct(Transaction.id)).filter(agent_draft),
        )
        .select_from(Transaction)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .join(Account, Account.id == Posting.account_id)
        .outerjoin(flagged, flagged.c.id == Transaction.id)
        .where(Account.is_virtual.is_(False), is_flagged | agent_draft)
        .group_by(Account.id)
        .order_by(Account.name, Account.id)
    )
    if account_id is not None:
        account_counts = account_counts.where(Account.id == account_id)
    accounts = session.execute(account_counts).all()
    return {
        "total": totals[0],
        "uncategorized": totals[1],
        "reconciliation_adjustments": totals[2],
        "pending": totals[3],
        "oldest_date": totals[4],
        "agent_pending": session.scalar(select(func.count()).where(agent_draft)),
        "uncategorized_other": other_block(totals[5], totals[6], totals[7]),
        "accounts": [
            dict(
                zip(
                    (
                        "account_id",
                        "path",
                        "name",
                        "total",
                        "uncategorized",
                        "reconciliation_adjustments",
                        "pending",
                        "agent_pending",
                    ),
                    row,
                    strict=True,
                )
            )
            for row in accounts
        ],
    }


BATCH_DEFAULT = 10
BATCH_CAP = 25


def batch(
    session: Session,
    *,
    limit: int = BATCH_DEFAULT,
    account_ref: str | None = None,
    reason: str | None = None,
    offset: int = 0,
    attention: bool = False,
) -> dict[str, Any]:
    """The rows that need review, newest first, each with what it takes to
    fix it in one round-trip: its reason, account, payee, description,
    amount, status and category. A row with no category is fixed by
    categorizing it (update_transaction, or a rule for the payee); a
    reconciliation adjustment by recategorizing or splitting it, or accepting
    it. ``reason`` keeps the rows flagged for that reason only (the
    needs-attention types list each reason on its own, #750); ``offset``
    skips the rows of earlier pages in the same order, so a caller can page
    every row (``remaining`` counts what is left after this page)."""
    from purser import ledger as ledger_service
    from purser.ledger import LedgerError

    if reason is not None and reason not in REASONS:
        raise LedgerError(f"reason must be one of {', '.join(REASONS)}")
    if offset < 0:
        raise LedgerError("offset must not be negative")
    if attention:
        if reason not in (None, REASON_UNCATEGORIZED):
            raise LedgerError("attention uses the uncategorized review reason")
        reason = REASON_UNCATEGORIZED
    limit = max(1, min(limit, BATCH_CAP))
    account = ledger_service.resolve_account(session, account_ref) if account_ref else None
    # One account's batch builds the set for that account's rows only (#1433).
    flagged_stmt = flagged_rows(account_id=account.id if account is not None else None)
    if reason is not None:
        flagged_stmt = flagged_stmt.where(flagged_stmt.selected_columns[1] == reason)
    if attention:
        return _attention_batch(session, flagged_stmt, limit=limit, offset=offset)

    flagged = flagged_stmt.subquery("flagged")
    stmt = (
        select(Transaction, flagged.c.reason)
        .join(flagged, flagged.c.id == Transaction.id)
        .order_by(Transaction.date.desc(), Transaction.id.desc())
    )
    total = int(session.scalar(select(func.count()).select_from(flagged)) or 0)
    rows = session.execute(stmt.options(*_batch_options()).offset(offset).limit(limit)).all()
    return {
        "total": total,
        "rows": [_row_payload(tx, row_reason, attention=False) for tx, row_reason in rows],
        "remaining": max(0, total - offset - len(rows)),
    }


def _batch_options() -> tuple[Any, ...]:
    return (
        selectinload(Transaction.postings).joinedload(Posting.account),
        joinedload(Transaction.payee),
    )


def _attention_batch(
    session: Session, flagged: Select[uuid.UUID, str], *, limit: int, offset: int
) -> dict[str, Any]:
    since, _ = attention_cutoff()
    # A page and both counts share one traversal of the review predicate.
    # The count gives an answer even when the requested offset has no rows.
    review_set = flagged.cte("attention_review_set")
    dates = (
        select(review_set.c.id, review_set.c.reason, Transaction.date.label("day"))
        .join(Transaction, Transaction.id == review_set.c.id)
        .cte("attention_review_days")
    )
    recent = dates.c.day >= since
    counts = select(
        func.count().filter(recent).label("total"), func.count().filter(~recent).label("older")
    ).subquery()
    page = (
        select(dates.c.id, dates.c.reason, dates.c.day)
        .where(recent)
        .order_by(dates.c.day.desc(), dates.c.id.desc())
        .offset(offset)
        .limit(limit)
        .subquery()
    )
    results = session.execute(
        select(Transaction, page.c.reason, counts.c.total, counts.c.older)
        .select_from(counts)
        .outerjoin(page, true())
        .outerjoin(Transaction, Transaction.id == page.c.id)
        .options(*_batch_options())
        .order_by(page.c.day.desc(), page.c.id.desc())
    ).all()
    total, older = results[0][2:]
    rows = [_row_payload(tx, reason, attention=True) for tx, reason, _, _ in results if tx]
    return {
        "total": total,
        "rows": rows,
        "remaining": max(0, total - offset - len(rows)),
        "older": {
            "count": older,
            "q": f"category:uncategorized is:needs-review status:pending,posted date:<{since}",
        },
    }


def _row_payload(tx: Transaction, reason: str, *, attention: bool) -> dict[str, Any]:
    real = next((p for p in tx.postings if not p.account.is_virtual), None)
    if tx.split_account_id is not None:
        real = next((p for p in tx.postings if p.account_id == tx.split_account_id), real)
    categories = [p for p in tx.postings if p.account.is_virtual]
    return {
        "id": str(tx.id),
        "date": tx.date.isoformat(),
        "account": real.account.path if real else None,
        "payee": tx.payee.name if tx.payee else None,
        "description": tx.description,
        "amount": str(real.amount) if real else None,
        "status": tx.status,
        "reason": reason,
        # A split names no single category; its lines are on get_transaction.
        "category": categories[0].account.path if len(categories) == 1 else None,
        **(
            {
                "account_id": str(real.account.id) if real else None,
                "account_name": real.account.name if real else None,
                "currency": real.account.currency if real else None,
                "is_split": tx.split_account_id is not None or len(categories) != 1,
            }
            if attention
            else {}
        ),
    }
