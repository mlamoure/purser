"""Property tests for voiding and restoring bank rows (issue #637, decision
166; CLAUDE.md guardrail 3: ledger invariants get property tests).

A synthetic feed account whose bank reports 1000.00 in every fetch and whose
drift basis is pinned to pending-inclusive: its real rows (one of them a
pending that posts later under its own identity), and duplicates of some of
them (the same charge a day later under another description). The first
SYNC fetch brings every real row and some duplicates; a later non-sync fetch
(a refetch or a backfill) may bring more before the account takes its
starting balance from the bank, which reads the sync fetch (decision 123).
Every step commits, so rows written in different steps have different
``created_at``.

Over random interleavings of later fetches, re-imports, the pending posting,
amount corrections, recategorizations, voids (of corrected rows too),
restores, void-restore-void, void-then-restore, a purge with
--include-corrections plus a replay, and removing and setting the starting
balance again, a model keeps, per bank line, its live amount and what the
starting balance's stored sums hold for it (``counted``: its amount when the
starting balance was set, taken out by a void, put back by a restore). After
EVERY step:

- postings per (transaction, currency) sum to zero; every correction is a
  reversal pair; each bank line is held by exactly one row;
- the starting balance is 1000.00 less what the sums hold, the balance is
  that plus every live line, and the comparison difference is that balance
  less the bank's 1000.00;
- the stored running balance equals the postings sum on every date, and the
  account's net worth contribution equals its balance;
- each voided bank line (its first row, the row voided, the zero row) is in
  no pool, asked through the pool's own query;
- a void followed by a restore returns every figure exactly;
- after a replay, voiding a line the starting balance counted fails closed
  until the starting balance is set again.

Re-importing any archived fetch adds no row. All money is Decimal; the rows
are synthetic.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import HealthCheck, event, example, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from purser import (
    audit,
    balances,
    categorize,
    db,
    ledger,
    lineage,
    matching,
    networth,
    review,
    rules,
    schedules,
    starting_balance,
    voids,
)
from purser.admin import feed_repair
from purser.core import ledger as core
from purser.feed import importer, reconcile
from purser.feed import service as feed_service
from purser.feed.snapshot import account_snapshot
from purser.ledger import LedgerError, RowChanged
from purser.models import (
    Account,
    ApiToken,
    Connection,
    Posting,
    Transaction,
    TransactionVoid,
    User,
)
from tests.conftest import now, today
from tests.test_feed import payload_of

_SETTINGS = settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

BANK = Decimal("1000.00")
PENDING = 7
# (days ago, amount, description, the real row it duplicates or None).
# Real amounts are distinct; a duplicate is its real row a day later. The
# last real row arrives pending and posts later under its own identity.
POOL: list[tuple[int, Decimal, str, int | None]] = [
    (12, Decimal("-12.99"), "STREAMCO", None),
    (11, Decimal("-41.17"), "GROCER", None),
    (10, Decimal("250.00"), "PAYROLL", None),
    (9, Decimal("-80.00"), "LOAN INTEREST", None),
    (11, Decimal("-12.99"), "STREAMCO 0423", 0),
    (10, Decimal("-41.17"), "GROCER #12", 1),
    (8, Decimal("-80.00"), "LOAN INTEREST ITEMIZED", 3),
    (3, Decimal("-40.00"), "FUEL STOP", None),
]
REAL = {i for i, row in enumerate(POOL) if row[3] is None}
DUPS = sorted(i for i, row in enumerate(POOL) if row[3] is not None)
_index = st.integers(min_value=0, max_value=len(POOL) - 1)
_dups = st.sets(st.sampled_from(DUPS), max_size=len(DUPS))
_delta = st.sampled_from([Decimal("-2.01"), Decimal("0.50"), Decimal("-0.25")])
_operation = st.one_of(
    st.tuples(st.just("import"), _dups),
    st.tuples(st.just("reimport"), st.integers(min_value=0, max_value=20)),
    st.tuples(st.just("post_pending")),
    st.tuples(st.just("void"), _index),
    st.tuples(st.just("void"), st.sampled_from(DUPS)),
    st.tuples(st.just("restore"), _index),
    st.tuples(st.just("void_restore_void"), _index),
    st.tuples(st.just("void_then_restore"), _index),
    st.tuples(st.just("recategorize"), _index),
    st.tuples(st.just("correct"), _index, _delta),
    st.tuples(st.just("purge_replay")),
    st.tuples(st.just("reset_starting_balance")),
    # Composites, so a void meets a purge and replay, and a correction meets
    # a void, often enough.
    st.tuples(st.just("void_then_purge"), _index),
    st.tuples(st.just("correct_then_void"), st.sampled_from(DUPS), _delta),
)


def _day(days_ago: int) -> date:
    return today() - timedelta(days=days_ago)


class _Feed:
    """The account, its archived fetches and the model.

    Per bank line: ``amount`` (its live amount), ``counted`` (what the
    starting balance's stored sums hold for it), ``given`` (what its live
    void took out), ``voided_amount`` (the voided row's amount, which a
    restore brings back), ``existed`` (in the ledger when the starting
    balance was set) and ``uncertain`` (a replay re-landed it since, so what
    the sums counted can no longer be read from its rows)."""

    def __init__(self, session: Session, first_dups: set[int], late_dups: set[int]) -> None:
        self.session = session
        suffix = uuid.uuid4().hex[:10]
        self.external_id = f"VOID-{suffix}"
        connection = Connection(provider="simplefin", status="active")
        session.add(connection)
        session.flush()
        self.connection_id = connection.id
        account = ledger.create_account(
            session,
            name=f"Void {suffix}",
            type_="checking",
            path=f"assets.void_{suffix}",
            connection_id=connection.id,
            external_id=self.external_id,
            actor_token_id=None,
        )
        account.drift_basis_override = "pending_inclusive"
        self.account_id = account.id
        self.other = ledger.ensure_category_path(
            session, f"expenses.void_{suffix}", actor_token_id=None
        )
        user = User(email=f"void_{suffix}@example.com")
        session.add(user)
        session.flush()
        token = ApiToken(
            user_id=user.id,
            name=f"tok_{suffix}",
            token_hash=uuid.uuid4().hex,
            scopes=["read", "write"],
            kind="session",
        )
        session.add(token)
        session.commit()
        self.token_id = token.id
        self.archived: list[uuid.UUID] = []
        self.hash_of: dict[int, str] = {}
        self.imported: set[int] = set()
        self.voided: set[int] = set()
        self.pending_posted = False
        self.amount: dict[int, Decimal] = {}
        self.counted: dict[int, Decimal] = {}
        self.given: dict[int, Decimal] = {}
        self.voided_amount: dict[int, Decimal] = {}
        self.void_after_set: dict[int, bool] = {}
        self.existed: set[int] = set()
        self.uncertain: set[int] = set()
        # The first SYNC fetch: the starting balance reads it, later fetches
        # (a refetch, a backfill) notwithstanding.
        first = self.import_(REAL | first_dups)
        audit.record(
            session,
            actor_token_id=None,
            action="connection.sync",
            entity_type="connection",
            entity_id=self.connection_id,
            after={"raw_fetch_id": str(first)},
        )
        session.commit()
        if late_dups - first_dups:
            self.import_(REAL | first_dups | late_dups)
        self.set_starting_balance()

    @property
    def token(self) -> ApiToken:
        token = self.session.get(ApiToken, self.token_id)
        assert token is not None
        return token

    # -- the bank --------------------------------------------------------

    def payload(self, indices: set[int]) -> dict:
        rows = [
            {
                "id": f"row-{i}",
                "posted": int((now() - timedelta(days=POOL[i][0])).timestamp()),
                "amount": str(POOL[i][1]),
                "description": POOL[i][2],
                **({"pending": True} if i == PENDING and not self.pending_posted else {}),
            }
            for i in sorted(indices)
        ]
        return payload_of(
            rows,
            account_id=self.external_id,
            balance=str(BANK),
            balance_date=int(now().timestamp()),
        )

    def import_(self, indices: set[int]) -> uuid.UUID:
        raw = feed_service._archive_payload(self.session, self.connection_id, self.payload(indices))
        self.archived.append(raw.id)
        importer.import_fetch(self.session, raw, window_start=None)
        self.session.commit()
        for i in indices - self.imported:
            self.amount[i] = POOL[i][1]
            self.counted[i] = Decimal(0)
        self.imported |= indices
        self._learn_hashes()
        return raw.id

    def set_starting_balance(self) -> None:
        starting_balance.set_from_bank(
            self.session, account_id=self.account_id, actor_token_id=None
        )
        self.session.commit()
        self.mark_set()

    def mark_set(self) -> None:
        for i in self.imported:
            self.counted[i] = Decimal(0) if i in self.voided else self.amount[i]
            self.void_after_set[i] = False
        self.existed = set(self.imported)
        self.uncertain = set()

    def _learn_hashes(self) -> None:
        names = {desc: i for i, (_d, _a, desc, _of) in enumerate(POOL)}
        for tx in self.session.execute(
            select(Transaction).where(
                Transaction.content_hash.is_not(None),
                Transaction.status.in_(["pending", "posted"]),
                Transaction.id.in_(
                    select(Posting.transaction_id).where(Posting.account_id == self.account_id)
                ),
            )
        ).scalars():
            i = names.get(tx.description or "")
            if i is not None:
                self.hash_of[i] = tx.content_hash  # type: ignore[assignment]

    # -- reading the ledger ---------------------------------------------------

    def bank_row(self, i: int) -> Transaction:
        return self.session.execute(
            select(Transaction).where(Transaction.content_hash == self.hash_of[i])
        ).scalar_one()

    def head(self, i: int) -> Transaction:
        row = self.bank_row(i)
        return ledger.get_transaction(
            self.session, lineage.current_rows(self.session, [row.id])[row.id]
        )

    def rows(self) -> list[Transaction]:
        touching = select(Posting.transaction_id).where(Posting.account_id == self.account_id)
        return list(
            self.session.execute(select(Transaction).where(Transaction.id.in_(touching))).scalars()
        )

    def balance(self) -> Decimal:
        return ledger.account_balances(self.session, [self.account_id]).get(
            self.account_id, Decimal(0)
        )

    def figures(self) -> dict[str, Any]:
        """Every figure a void must keep right: balance, comparison difference,
        starting balance, running balances on every date, net worth."""
        session = self.session
        account = session.get(Account, self.account_id)
        assert account is not None
        snapshot = account_snapshot(session, account)
        assert snapshot.comparison is not None
        sb = starting_balance.get(session, self.account_id)
        assert sb is not None
        balances.recompute_running(session)
        days = sorted({_day(d) for d, _a, _desc, _of in POOL} | {today() - timedelta(days=40)})
        worth = networth.net_worth_on(session, [today()])[today()]
        mine = [b["value"] for b in worth["breakdown"] if b["account_id"] == self.account_id]
        session.commit()
        return {
            "balance": self.balance(),
            "difference": Decimal(snapshot.comparison.difference),
            "starting": Decimal(sb.amount),
            "running": {d: balances.balance_asof(session, self.account_id, d) for d in days},
            "networth": mine[0] if mine else Decimal(0),
        }

    def voided_line_ids(self, i: int) -> set[uuid.UUID]:
        record = self.session.execute(
            select(TransactionVoid).where(
                TransactionVoid.restored_at.is_(None),
                TransactionVoid.content_hash == self.hash_of[i],
            )
        ).scalar_one()
        return {x for x in (record.bank_row_id, record.original_id, record.head_id) if x}


def _voidable(feed: _Feed, i: int) -> bool:
    """A line the property voids: imported, and not the pending while it is
    still one (a pending's void does not move the starting balance)."""
    return i in feed.imported and not (i == PENDING and not feed.pending_posted)


def _void(feed: _Feed, i: int) -> bool:
    """Void line ``i``; False when it fails closed (expected exactly for a
    line the starting balance counted that a replay re-landed since)."""
    expect_refusal = i in feed.uncertain and feed.counted[i] != 0
    try:
        voids.void(
            feed.session,
            tx_id=feed.head(i).id,
            token=feed.token,
            reason="other",
            note="synthetic test row",
        )
    except LedgerError as exc:
        feed.session.rollback()
        assert expect_refusal and "cannot tell" in str(exc), (i, exc)
        event("a void after a replay failed closed")
        return False
    assert not expect_refusal, f"line {i} was voided though a replay re-landed it"
    feed.session.commit()
    feed.voided.add(i)
    feed.given[i] = feed.counted[i]
    feed.counted[i] = Decimal(0)
    feed.voided_amount[i] = feed.amount[i]
    feed.void_after_set[i] = True
    return True


def _restore(feed: _Feed, i: int) -> None:
    voids.restore(feed.session, tx_id=feed.bank_row(i).id, token=feed.token)
    feed.session.commit()
    feed.voided.discard(i)
    feed.amount[i] = feed.voided_amount[i]
    if feed.void_after_set[i]:
        feed.counted[i] = feed.given[i]
    else:  # set while voided: the sums take the restored row
        feed.counted[i] = feed.amount[i]


def _apply(feed: _Feed, op: tuple) -> None:
    session = feed.session
    kind = op[0]
    if kind == "import":
        feed.import_(REAL | set(op[1]))
        return
    if kind == "reimport":
        raw = session.get(feed_service.RawFetch, feed.archived[op[1] % len(feed.archived)])
        stats = importer.import_fetch(session, raw, window_start=None)  # type: ignore[arg-type]
        session.commit()
        assert stats["imported"] == 0, stats
        return
    if kind == "post_pending":
        if feed.pending_posted:
            return
        feed.pending_posted = True
        feed.import_(set(feed.imported))
        event("the pending posted under its identity")
        return
    if kind == "reset_starting_balance":
        # The one-call remedy a refused void names: set again in place.
        starting_balance.reset_from_bank(session, account_id=feed.account_id, actor_token_id=None)
        session.commit()
        feed.mark_set()
        return
    if kind == "purge_replay":
        account = session.get(Account, feed.account_id)
        assert account is not None
        feed_repair.execute_purge(
            session, account, since=None, actor_token_id=None, include_corrections=True
        )
        session.commit()
        totals = feed_repair.execute_replay(session, list(feed.archived), actor_token_id=None)
        assert totals.get("voids_reapplied", 0) == len(feed.voided), totals
        # The corrections go with the purge; every line re-lands as the bank
        # sent it, and what the starting balance counted for a line in the
        # ledger when it was set can no longer be read from its rows.
        for i in feed.imported:
            feed.amount[i] = POOL[i][1]
            if i in feed.voided:
                feed.voided_amount[i] = POOL[i][1]
        feed.uncertain = set(feed.existed)
        event(f"replay re-applied {min(len(feed.voided), 3)} voids")
        return
    i = op[1]
    if not _voidable(feed, i):
        return
    if kind == "void_then_purge":
        if i not in feed.voided:
            _void(feed, i)
            _assert_invariants(feed)
        _apply(feed, ("purge_replay",))
        return
    if kind == "correct_then_void":
        if i in feed.voided:
            return
        _apply(feed, ("correct", i, op[2]))
        _assert_invariants(feed)
        if _void(feed, i):
            event("corrected, then voided")
        return
    if kind == "void":
        if i in feed.voided:
            try:
                voids.void(
                    session, tx_id=feed.head(i).id, token=feed.token, reason="other", note="x"
                )
            except LedgerError:
                session.rollback()
                event("void of a voided row refused")
                return
            raise AssertionError("a voided row was voided again")
        _void(feed, i)
    elif kind == "restore":
        if i not in feed.voided:
            try:
                voids.restore(session, tx_id=feed.bank_row(i).id, token=feed.token)
            except LedgerError:
                session.rollback()
                return
            raise AssertionError("a live row was restored")
        _restore(feed, i)
    elif kind == "void_restore_void":
        if i in feed.voided or not _void(feed, i):
            return
        _assert_invariants(feed)
        _restore(feed, i)
        _assert_invariants(feed)
        _void(feed, i)
        event("void, restore, void")
    elif kind == "void_then_restore":
        if i in feed.voided:
            return
        before = feed.figures()
        if not _void(feed, i):
            return
        _restore(feed, i)
        assert feed.figures() == before
        event("void then restore: every figure unchanged")
    else:  # recategorize, correct
        head = feed.head(i)
        if i in feed.voided:
            try:
                ledger.update_transaction(
                    session, tx_id=head.id, token=feed.token, category_ref=str(feed.other.id)
                )
            except RowChanged:
                session.rollback()
                event("an edit of a voided row refused")
                return
            raise AssertionError("a voided zero row was edited")
        if kind == "recategorize":
            ledger.update_transaction(
                session, tx_id=head.id, token=feed.token, category_ref=str(feed.other.id)
            )
        else:
            new = feed.amount[i] + op[2]
            if new == 0:
                return
            ledger.update_transaction(session, tx_id=head.id, token=feed.token, amount=new)
            feed.amount[i] = new
            event("an amount corrected")
        session.commit()


def _pool_hits(feed: _Feed, i: int, ids: set[uuid.UUID]) -> dict[str, set[uuid.UUID]]:
    """Each pool's own query, and which of the voided line's ids it holds."""
    session = feed.session
    day = _day(POOL[i][0])
    amount = POOL[i][1]
    hits: dict[str, set[uuid.UUID]] = {
        "unmatched": {
            r["transaction_id"] for r in matching.list_unmatched(session, direction="posted")
        },
        "bill_candidates": {t.id for t in matching._candidates_for(session, feed.account_id, day)},
        "transfer_pool": {t.id for t in matching._bank_line_rows(session)},
        "schedule_history": {
            t.id for t in schedules._history_rows(session, today() - timedelta(days=60))
        },
        "categorize_pass": {t.id for t in categorize._uncategorized_rows(session)},
        "rules_live": set(
            session.execute(
                select(Transaction.id).where(*rules._live_conditions(), Transaction.id.in_(ids))
            ).scalars()
        ),
        "review": {
            tx_id for tx_id, _reason in session.execute(review.flagged_rows(ids=list(ids))).all()
        },
    }
    # A pending of the same amount dated on the voided line: the posted
    # successor picks (the vanished-pending reconcile and the transfer
    # memory's) must not take the voided bank row.
    with session.begin_nested() as savepoint:
        category = importer._uncategorized(session, income=amount > 0)
        pending = ledger.create_flat_transaction(
            session,
            account_ref=str(feed.account_id),
            category_ref=str(category.id),
            amount=amount,
            date=day,
            requested_status=core.Status.PENDING,
            origin=core.Origin.IMPORT,
            token=None,
            content_hash=f"probe-{uuid.uuid4().hex}",
        )
        picked = reconcile.find_posted_replacement(session, pending, feed.account_id)
        hits["posted_successor"] = {picked.id} if picked is not None else set()
        hits["open_pending_successor"] = set(
            lineage.open_pending_successors(session, [pending.id]).values()
        )
        savepoint.rollback()
    return {name: found & ids for name, found in hits.items()}


def _assert_invariants(feed: _Feed) -> None:
    session = feed.session
    rows = feed.rows()
    by_id = {t.id: t for t in rows}
    replaced = {t.reverses_id for t in rows if t.reverses_id is not None}

    for tx in rows:
        if tx.status in ("pending", "posted"):
            totals: dict[str, Decimal] = {}
            for p in tx.postings:
                totals[p.currency.strip()] = totals.get(p.currency.strip(), Decimal(0)) + Decimal(
                    p.amount
                )
            assert all(total == 0 for total in totals.values()), (tx.id, totals)
    for tx in rows:
        depth, node = 0, tx
        while node.reverses_id is not None:
            node = by_id[node.reverses_id]
            depth += 1
        if depth % 2 == 1:
            parent = by_id[tx.reverses_id]  # type: ignore[index]
            negated = sorted((p.account_id, -Decimal(p.amount)) for p in parent.postings)
            assert sorted((p.account_id, Decimal(p.amount)) for p in tx.postings) == negated
            assert tx.id in replaced, f"reversal {tx.id} has no replacement"
    hashes = [t.content_hash for t in rows if t.content_hash is not None]
    assert len(hashes) == len(set(hashes)) == len(feed.imported)

    # What the model says: the starting balance is the bank's figure less
    # what the stored sums hold; the balance adds every live line to it.
    counted = sum(feed.counted.values(), Decimal(0))
    live = sum((feed.amount[i] for i in feed.imported - feed.voided), Decimal(0))
    figures = feed.figures()
    assert figures["starting"] == BANK - counted, (figures, feed.counted)
    assert figures["balance"] == BANK - counted + live
    assert figures["difference"] == figures["balance"] - BANK
    assert figures["networth"] == figures["balance"]

    # The stored running balance equals the postings sum on every date.
    countable = [t for t in rows if t.status in ("pending", "posted")]
    for day, stored in figures["running"].items():
        total = sum(
            (
                Decimal(p.amount)
                for t in countable
                if t.date <= day
                for p in t.postings
                if p.account_id == feed.account_id
            ),
            Decimal(0),
        )
        assert stored == total, (day, stored, total)

    # Each voided bank line is in no pool, through the pool's own query; a
    # live line's head is no zero row.
    for i in feed.voided:
        ids = feed.voided_line_ids(i)
        assert feed.bank_row(i).id in ids
        hits = _pool_hits(feed, i, ids)
        assert not any(hits.values()), (i, hits)
    for i in feed.imported - feed.voided:
        assert not voids.voided_ids(session, [feed.head(i).id, feed.bank_row(i).id])
    live = session.execute(
        select(func.count())
        .select_from(TransactionVoid)
        .where(TransactionVoid.account_id == feed.account_id, TransactionVoid.restored_at.is_(None))
    ).scalar_one()
    assert live == len(feed.voided)
    session.commit()


# Its own time limit (#1444): about 2 minutes on a loaded developer box, and
# CI runs about three times slower. clean_db, once for all the examples (each
# makes its own account): every import pairs against the whole ledger, so
# without it the run time was whatever the previous test left, 33 minutes
# after the 30,000-row Quicken import.
@pytest.mark.timeout(900)
@pytest.mark.usefixtures("clean_db")
@_SETTINGS
@given(_dups, _dups, st.lists(_operation, min_size=1, max_size=8))
# The reviews' findings, pinned: a first-fetch duplicate categorized and then
# voided; void, restore, void; void, purge and replay, restore; a duplicate a
# late fetch brought before the starting balance was set; an amount
# corrected before a void; the pending posted after the starting balance was
# set and then voided; a void after a replay failing closed until the
# starting balance is set again.
@example(first_dups={4}, late_dups=set(), ops=[("recategorize", 4), ("void", 4), ("restore", 4)])
@example(first_dups={4}, late_dups=set(), ops=[("void_restore_void", 4)])
@example(first_dups={4}, late_dups=set(), ops=[("void", 4), ("purge_replay",), ("restore", 4)])
@example(first_dups=set(), late_dups={5}, ops=[("void", 5), ("restore", 5)])
@example(first_dups={6}, late_dups=set(), ops=[("correct_then_void", 6, Decimal("-2.01"))])
@example(first_dups=set(), late_dups=set(), ops=[("post_pending",), ("void", PENDING)])
@example(
    first_dups={4},
    late_dups=set(),
    ops=[("purge_replay",), ("void", 4), ("reset_starting_balance",), ("void", 4)],
)
@example(
    first_dups=set(),
    late_dups=set(),
    ops=[("void", 1), ("reset_starting_balance",), ("restore", 1), ("void", 1)],
)
def test_voids_keep_the_ledger_invariants(
    migrated_engine: Engine, first_dups: set[int], late_dups: set[int], ops: list
) -> None:
    with db.get_sessionmaker()() as session:
        feed = _Feed(session, first_dups, late_dups)
        _assert_invariants(feed)
        for op in ops:
            _apply(feed, op)
            _assert_invariants(feed)
        # Restoring every void leaves every line counted as the model says.
        for i in sorted(feed.voided):
            _restore(feed, i)
        _assert_invariants(feed)
