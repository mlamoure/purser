"""One bank line settles one bill under concurrent requests (#824 round 4,
item 1; DESIGN §5, decision 177).

A correction leaves a match on the row it was decided on, so every row of a
correction chain carries one bank line. Two requests that each match a
different row of one chain must not both settle a bill: ``_execute_match``
locks the whole chain before it reads the chain's matches, and a sibling
proposal is withdrawn only while it is still proposed.

Two real sessions per test, the second in a thread; the first holds its
uncommitted work while the second runs. Synthetic data only; dates from the
pinned clock (#533); money is Decimal (guardrail 1).
"""

import threading
import time
import uuid
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from purser import db, ledger, lineage, matching
from purser.core import ledger as core
from purser.ledger import LedgerError
from purser.models import ApiToken, AuditLog, Match, Transaction, User
from tests.conftest import today

CHECKING = "assets.checking"
BILLS = "expenses.bills"
UTILITIES = "expenses.utilities"
AMOUNT = Decimal("-180.00")


def _session() -> Session:
    return db.get_sessionmaker()()


def _token(session: Session, token_id: uuid.UUID) -> ApiToken:
    token = session.get(ApiToken, token_id)
    assert token is not None
    return token


class Line:
    """Two open bills (no hand entries: origin system, no schedule), a bank
    row X and, after a person recategorized it, its replacement X'."""

    def __init__(self, *, propose_first: bool) -> None:
        with _session() as session:
            user = User(email=f"lock_{uuid.uuid4().hex[:8]}@example.com")
            session.add(user)
            session.flush()
            token = ApiToken(
                user_id=user.id, name="op", token_hash=uuid.uuid4().hex, scopes=["read", "write"]
            )
            session.add(token)
            ledger.create_account(
                session, name="Checking", type_="checking", path=CHECKING, actor_token_id=None
            )
            ledger.ensure_category_path(session, BILLS, actor_token_id=None)
            ledger.ensure_category_path(session, UTILITIES, actor_token_id=None)
            bills = [
                ledger.create_flat_transaction(
                    session,
                    account_ref=CHECKING,
                    category_ref=BILLS,
                    amount=AMOUNT,
                    date=today(),
                    payee_name="City Power",
                    requested_status=core.Status.EXPECTED,
                    origin=core.Origin.SYSTEM,
                    token=None,
                )
                for _ in range(2)
            ]
            bank = ledger.create_flat_transaction(
                session,
                account_ref=CHECKING,
                category_ref=BILLS,
                amount=AMOUNT,
                date=today(),
                payee_name="City Power",
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=f"lock-{uuid.uuid4().hex}",
            )
            session.commit()
            self.token_id = token.id
            self.e1, self.e2 = bills[0].id, bills[1].id
            self.x = bank.id
        self.proposal: uuid.UUID | None = None
        if propose_first:
            with _session() as session:
                proposal = matching.propose_pair(
                    session,
                    expected=matching._load_tx(session, self.e1),
                    posted=matching._load_tx(session, self.x),
                    reason="estimate",
                    actor_token_id=None,
                    via="test",
                )
                session.commit()
                self.proposal = proposal.id
        with _session() as session:
            replacement = ledger.update_transaction(
                session,
                tx_id=self.x,
                token=_token(session, self.token_id),
                category_ref=UTILITIES,
            )
            session.commit()
            self.x2 = replacement.id
        assert self.x2 != self.x


def _in_thread(work: Callable[[], None]) -> tuple[threading.Thread, list[BaseException]]:
    errors: list[BaseException] = []

    def run() -> None:
        try:
            work()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def _wait_until_blocked_or_done(engine: Engine, thread: threading.Thread) -> bool:
    """True once a backend waits on a lock, False when the thread finished
    first (it never waited)."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not thread.is_alive():
            return False
        with engine.connect() as conn:
            waiting = conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND datname = current_database()"
                )
            ).scalar_one()
        if waiting:
            return True
        time.sleep(0.05)
    raise AssertionError("the second request neither waited nor finished")


def _confirmed_on_line(line: Line) -> list[Match]:
    with _session() as session:
        chain = lineage.correction_chains(session, [line.x])[line.x]
        return list(
            session.execute(
                select(Match).where(Match.posted_id.in_(chain), Match.state == "confirmed")
            ).scalars()
        )


def _void_without_a_live_match(line: Line) -> list[uuid.UUID]:
    """Bills voided under a bank row that no live match settles: neither
    settled nor due."""
    with _session() as session:
        stranded = []
        for bill_id in (line.e1, line.e2):
            bill = session.get(Transaction, bill_id)
            assert bill is not None
            if bill.status != "void":
                continue
            live = session.execute(
                select(Match).where(Match.expected_id == bill_id, Match.state == "confirmed")
            ).scalar_one_or_none()
            if live is None:
                stranded.append(bill_id)
        return stranded


def _second_matches(line: Line, expected: uuid.UUID, posted: uuid.UUID) -> Callable[[], None]:
    def work() -> None:
        with _session() as session:
            matching.manual_match(
                session,
                expected_id=expected,
                posted_id=posted,
                token=_token(session, line.token_id),
            )
            session.commit()

    return work


def test_two_manual_matches_on_one_chain_settle_one_bill(
    clean_db: None, migrated_engine: Engine
) -> None:
    """(a) A matches E1 to the corrected original X and flushes without
    committing; B matches E2 to the replacement X' and commits; A commits.
    Before: two confirmed matches on one bank line. Now B waits for A's
    chain lock and is refused once A commits."""
    line = Line(propose_first=False)
    first = _session()
    try:
        matching.manual_match(
            first,
            expected_id=line.e1,
            posted_id=line.x,
            token=_token(first, line.token_id),
        )
        first.flush()
        thread, errors = _in_thread(_second_matches(line, line.e2, line.x2))
        blocked = _wait_until_blocked_or_done(migrated_engine, thread)
        first.commit()
    finally:
        first.close()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert blocked, "the second match did not wait for the first's chain lock"
    assert len(errors) == 1 and isinstance(errors[0], matching.BankLineHeld), errors
    confirmed = _confirmed_on_line(line)
    assert [(m.expected_id, m.posted_id) for m in confirmed] == [(line.e1, line.x)]
    assert _void_without_a_live_match(line) == []
    with _session() as session:
        e2 = session.get(Transaction, line.e2)
        assert e2 is not None and e2.status == "expected"


def test_a_confirmed_proposal_is_not_rejected_by_a_concurrent_match(
    clean_db: None, migrated_engine: Engine
) -> None:
    """(b) A confirms E1's open proposal on X and flushes; B matches E2 to X'.
    Before: B read the proposal as an open sibling, its UPDATE waited on A's
    row lock and, when A committed, set A's confirmed match to rejected — E1
    void with no live match, neither settled nor due. Now B waits for the
    chain lock and is refused; A's match stands."""
    line = Line(propose_first=True)
    assert line.proposal is not None
    first = _session()
    try:
        matching.confirm_match(first, match_id=line.proposal, token=_token(first, line.token_id))
        first.flush()
        thread, errors = _in_thread(_second_matches(line, line.e2, line.x2))
        blocked = _wait_until_blocked_or_done(migrated_engine, thread)
        first.commit()
    finally:
        first.close()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert blocked
    assert len(errors) == 1 and isinstance(errors[0], matching.BankLineHeld), errors
    with _session() as session:
        proposal = session.get(Match, line.proposal)
        assert proposal is not None and proposal.state == "confirmed"
    confirmed = _confirmed_on_line(line)
    assert [(m.expected_id, m.posted_id) for m in confirmed] == [(line.e1, line.x)]
    assert _void_without_a_live_match(line) == []


def test_the_replacement_matched_first_still_refuses_the_original(
    clean_db: None, migrated_engine: Engine
) -> None:
    """(a) the other way round: B's match on X' holds the line while A
    matches X; whichever commits first settles the bill."""
    line = Line(propose_first=False)
    first = _session()
    try:
        matching.manual_match(
            first,
            expected_id=line.e2,
            posted_id=line.x2,
            token=_token(first, line.token_id),
        )
        first.flush()
        thread, errors = _in_thread(_second_matches(line, line.e1, line.x))
        blocked = _wait_until_blocked_or_done(migrated_engine, thread)
        first.commit()
    finally:
        first.close()
    thread.join(timeout=30)
    assert blocked
    assert len(errors) == 1 and isinstance(errors[0], matching.BankLineHeld), errors
    confirmed = _confirmed_on_line(line)
    assert [(m.expected_id, m.posted_id) for m in confirmed] == [(line.e2, line.x2)]
    assert _void_without_a_live_match(line) == []


def test_an_automatic_pass_skips_a_chain_another_request_holds(
    clean_db: None, migrated_engine: Engine
) -> None:
    """The matcher's own pass never waits on a row lock (it may hold the
    balance watermark): while a request holds the chain, the pass leaves
    the line alone, and two passes over overlapping chains cannot deadlock
    because neither waits."""
    line = Line(propose_first=False)
    first = _session()
    try:
        matching.manual_match(
            first,
            expected_id=line.e1,
            posted_id=line.x,
            token=_token(first, line.token_id),
        )
        first.flush()
        done = threading.Event()

        def run_pass() -> None:
            with _session() as session:
                matching.run_matching(session)
                session.commit()
            done.set()

        thread, errors = _in_thread(run_pass)
        thread.join(timeout=30)
        assert done.is_set() and not errors, errors  # it never waited
        first.commit()
    finally:
        first.close()
    confirmed = _confirmed_on_line(line)
    assert [(m.expected_id, m.posted_id) for m in confirmed] == [(line.e1, line.x)]
    assert _void_without_a_live_match(line) == []


@pytest.mark.parametrize("state", ["confirmed", "rejected"])
def test_rescind_leaves_a_decided_match_alone(clean_db: None, state: str) -> None:
    """``_rescind`` withdraws a proposal only while it is still proposed: a
    match another session decided since it was read keeps its state."""
    line = Line(propose_first=True)
    assert line.proposal is not None
    with _session() as session:
        stale = session.get(Match, line.proposal)
        assert stale is not None and stale.state == "proposed"
        with _session() as other:
            other.execute(
                text("UPDATE matches SET state = :s WHERE id = :i"),
                {"s": state, "i": line.proposal},
            )
            other.commit()
        assert not matching._rescind(session, stale, reason="test")
        session.commit()
    with _session() as session:
        fresh = session.get(Match, line.proposal)
        assert fresh is not None and fresh.state == state


# ---------------------------------------------------------------------------
# #824 round 5: the decisions that read a match's state, or a bank row's live
# match, before the lock that protects it
# ---------------------------------------------------------------------------


class Bills:
    """A checking account with one person's token, where each test adds the
    bills and bank rows it needs (system bills, import bank rows)."""

    def __init__(self) -> None:
        with _session() as session:
            user = User(email=f"lock_{uuid.uuid4().hex[:8]}@example.com")
            session.add(user)
            session.flush()
            token = ApiToken(
                user_id=user.id, name="op", token_hash=uuid.uuid4().hex, scopes=["read", "write"]
            )
            session.add(token)
            ledger.create_account(
                session, name="Checking", type_="checking", path=CHECKING, actor_token_id=None
            )
            ledger.ensure_category_path(session, BILLS, actor_token_id=None)
            session.commit()
            self.token_id = token.id

    def bill(self, *, payee: str = "City Power", days: int = 0) -> uuid.UUID:
        with _session() as session:
            tx = _bill(session, payee=payee, days=days)
            session.commit()
            return tx.id

    def bank(
        self, *, payee: str = "City Power", days: int = 0, status: str = "posted"
    ) -> uuid.UUID:
        with _session() as session:
            tx = _bank(session, payee=payee, days=days, status=status)
            session.commit()
            return tx.id

    def manual_match(self, expected: uuid.UUID, posted: uuid.UUID) -> uuid.UUID:
        with _session() as session:
            match = matching.manual_match(
                session,
                expected_id=expected,
                posted_id=posted,
                token=_token(session, self.token_id),
            )
            session.commit()
            return match.id

    def propose(self, expected: uuid.UUID, posted: uuid.UUID) -> uuid.UUID:
        with _session() as session:
            match = matching.propose_pair(
                session,
                expected=matching._load_tx(session, expected),
                posted=matching._load_tx(session, posted),
                reason="estimate",
                actor_token_id=None,
                via="test",
            )
            session.commit()
            return match.id


def _bill(session: Session, *, payee: str = "City Power", days: int = 0) -> Transaction:
    return ledger.create_flat_transaction(
        session,
        account_ref=CHECKING,
        category_ref=BILLS,
        amount=AMOUNT,
        date=today() + timedelta(days=days),
        payee_name=payee,
        requested_status=core.Status.EXPECTED,
        origin=core.Origin.SYSTEM,
        token=None,
    )


def _bank(
    session: Session, *, payee: str = "City Power", days: int = 0, status: str = "posted"
) -> Transaction:
    return ledger.create_flat_transaction(
        session,
        account_ref=CHECKING,
        category_ref=BILLS,
        amount=AMOUNT,
        date=today() + timedelta(days=days),
        payee_name=payee,
        requested_status=core.Status(status),
        origin=core.Origin.IMPORT,
        token=None,
        content_hash=f"lock-{uuid.uuid4().hex}",
    )


def _race(
    engine: Engine, first: Callable[[Session], None], second: Callable[[Session], None]
) -> tuple[bool, list[BaseException]]:
    """``first`` runs and flushes in one session and holds its work while
    ``second`` runs (and commits) in another, in a thread; then the first
    commits. Returns whether the second waited on a lock, and its errors."""
    session = _session()
    try:
        first(session)
        session.flush()

        def work() -> None:
            with _session() as other:
                second(other)
                other.commit()

        thread, errors = _in_thread(work)
        blocked = _wait_until_blocked_or_done(engine, thread)
        session.commit()
    finally:
        session.close()
    thread.join(timeout=30)
    assert not thread.is_alive()
    return blocked, errors


def _open_bills() -> int:
    """Open expected rows on the account: a bill counted twice shows here."""
    with _session() as session:
        return len(
            session.execute(
                select(Transaction.id).where(
                    Transaction.status == "expected", Transaction.superseded_by.is_(None)
                )
            ).all()
        )


def _stranded() -> list[uuid.UUID]:
    """Expected rows voided under a bank row with no confirmed match and no
    release that opened a clone of them: neither settled nor due (a skipped
    bill has no superseded_by)."""
    with _session() as session:
        released = {
            (entry.before_after or {}).get("before", {}).get("expected_id")
            for entry in session.execute(
                select(AuditLog).where(AuditLog.action == "match.unmatch")
            ).scalars()
        }
        voided = session.execute(
            select(Transaction.id).where(
                Transaction.status == "void",
                Transaction.superseded_by.is_not(None),
                Transaction.id.in_(select(Match.expected_id)),
            )
        ).scalars()
        return [
            tx_id
            for tx_id in voided
            if str(tx_id) not in released
            and session.execute(
                select(Match.id).where(Match.expected_id == tx_id, Match.state == "confirmed")
            ).first()
            is None
        ]


def _confirmed_per_line() -> dict[uuid.UUID, int]:
    """Confirmed matches per bank line (the chain's root)."""
    with _session() as session:
        posted = list(
            session.execute(select(Match.posted_id).where(Match.state == "confirmed")).scalars()
        )
        roots = lineage.correction_roots(session, posted) if posted else {}
        counts: dict[uuid.UUID, int] = {}
        for row in posted:
            counts[roots[row]] = counts.get(roots[row], 0) + 1
        return counts


def _confirm(token_id: uuid.UUID, match_id: uuid.UUID) -> Callable[[Session], None]:
    def run(session: Session) -> None:
        matching.confirm_match(session, match_id=match_id, token=_token(session, token_id))

    return run


def test_a_reject_never_overwrites_a_concurrent_confirm(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Item 1: A confirms a proposal and flushes; B rejects it, waits on A's
    match row lock. Before: B's stale read said "proposed", so it set the
    confirmed match to rejected when A committed — the bill void, settled by
    nothing. Now B locks the match row first, reads it afresh and is refused
    with "decided since"."""
    bills = Bills()
    bill, bank = bills.bill(), bills.bank()
    proposal = bills.propose(bill, bank)

    def reject(session: Session) -> None:
        matching.reject_match(session, match_id=proposal, token=_token(session, bills.token_id))

    blocked, errors = _race(migrated_engine, _confirm(bills.token_id, proposal), reject)
    assert blocked
    assert len(errors) == 1 and isinstance(errors[0], LedgerError), errors
    assert "decided since" in str(errors[0])
    with _session() as session:
        match = session.get(Match, proposal)
        assert match is not None and match.state == "confirmed"
    assert _stranded() == []
    assert _confirmed_per_line() == {bank: 1}


def test_a_reject_never_overwrites_a_rule_confirmation(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Item 1, the pass's side: the pass's rule confirms a proposal (the
    matcher's own decision, under the same match row lock) while a person
    rejects it. The person waits and is refused."""
    bills = Bills()
    bill, bank = bills.bill(), bills.bank()
    proposal = bills.propose(bill, bank)

    def rule_confirms(session: Session) -> None:
        match = matching.get_match(session, proposal)
        matching._execute_match(
            session,
            expected=matching._load_tx(session, bill),
            posted_id=bank,
            score=match.score,
            variance=Decimal(0),
            token=None,
            auto=True,
            match=match,
            auto_rule="any",
        )

    def reject(session: Session) -> None:
        matching.reject_match(session, match_id=proposal, token=_token(session, bills.token_id))

    blocked, errors = _race(migrated_engine, rule_confirms, reject)
    assert blocked
    assert len(errors) == 1 and "decided since" in str(errors[0]), errors
    assert _stranded() == []
    assert _confirmed_per_line() == {bank: 1}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("unmatch", "unmatch"),
        ("unmatch", "return_to_review"),
        ("return_to_review", "unmatch"),
    ],
)
def test_one_match_is_undone_once(
    clean_db: None, migrated_engine: Engine, first: str, second: str
) -> None:
    """Item 2: two requests undo one confirmed match (a double-click, or an
    unmatch beside a send-back-to-review). Before: both read "confirmed"
    without a lock and both released it — two open copies of the bill, due
    twice. Now the release locks the match row and re-reads it: the second
    waits and is refused."""
    bills = Bills()
    bill, bank = bills.bill(), bills.bank()
    match_id = bills.manual_match(bill, bank)
    assert _open_bills() == 0

    def undo(how: str) -> Callable[[Session], None]:
        def run(session: Session) -> None:
            token = _token(session, bills.token_id)
            if how == "unmatch":
                matching.unmatch(session, match_id=match_id, token=token)
            else:
                matching.return_to_review(session, match_id=match_id, token=token)

        return run

    blocked, errors = _race(migrated_engine, undo(first), undo(second))
    assert blocked
    assert len(errors) == 1 and isinstance(errors[0], LedgerError), errors
    assert "not confirmed" in str(errors[0])
    assert _open_bills() == 1
    with _session() as session:
        unmatched = session.execute(
            select(Match.id).where(Match.state == "rejected", Match.id == match_id)
        ).all()
        assert len(unmatched) == 1
        live = session.execute(
            select(Match).where(Match.state.in_(["proposed", "confirmed"]))
        ).all()
        assert len(live) == (1 if first == "return_to_review" else 0)


def test_a_pending_voided_during_a_confirm_carries_the_match(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Item 3: a pending P with a proposal E→P; A confirms it and flushes;
    the feed voids P for its posted successor S. Before: the feed read P's
    live match (still the proposal) before its UPDATE waited on A's chain
    lock, so the confirmed match stayed on the void P and was never carried
    to S — S looked unmatched and could settle a second bill. Now the feed
    locks P's chain first and reads the match after: it is carried to S."""
    from purser.feed import reconcile

    bills = Bills()
    bill = bills.bill()
    pending = bills.bank(status="pending")
    proposal = bills.propose(bill, pending)
    successor: list[uuid.UUID] = []

    def feed_voids(session: Session) -> None:
        posted = _bank(session)
        successor.append(posted.id)
        reconcile.void_pending(session, matching._load_tx(session, pending), successor=posted)

    blocked, errors = _race(migrated_engine, _confirm(bills.token_id, proposal), feed_voids)
    assert blocked
    assert not errors, errors
    with _session() as session:
        match = session.get(Match, proposal)
        assert match is not None
        assert (match.state, match.posted_id) == ("confirmed", successor[0])
        expected = session.get(Transaction, bill)
        assert expected is not None and expected.superseded_by == successor[0]
    assert _stranded() == []
    assert _confirmed_per_line() == {successor[0]: 1}


def test_a_manual_void_during_a_confirm_releases_the_match(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Item 3, the manual path: a person voids the pending while another
    confirms the proposal on it. The void waits for the chain, then sees the
    confirmed match and releases it — the bill due again, not void beside a
    void row."""
    bills = Bills()
    bill = bills.bill()
    pending = bills.bank(status="pending")
    proposal = bills.propose(bill, pending)

    def person_voids(session: Session) -> None:
        ledger.transition_status(
            session,
            tx_id=pending,
            new_status=core.Status.VOID,
            token=_token(session, bills.token_id),
        )

    blocked, errors = _race(migrated_engine, _confirm(bills.token_id, proposal), person_voids)
    assert blocked
    assert not errors, errors
    with _session() as session:
        match = session.get(Match, proposal)
        assert match is not None and match.state == "rejected"
    assert _stranded() == []
    assert _open_bills() == 1


def test_a_pass_never_waits_on_an_expected_a_person_is_matching(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Item 4: a person's uncommitted match of E to a low-scoring row X; the
    pass picks Y for E in the review tier. Before: the proposal's INSERT
    waited on the unique index (one live match per expected) and failed with
    IntegrityError when the person committed, rolling back the whole pass.
    Now the pass locks E without waiting and skips it."""
    bills = Bills()
    bill = bills.bill()
    far = bills.bank(days=10)  # outside the date window: never a candidate
    near = bills.bank(payee="Northwind Gas")  # the review tier for the bill
    with _session() as session:
        expected = matching._load_tx(session, bill)
        best = matching._best_for_expected(
            session, expected, ledger.trade_cash_lineage_set(session)
        )
        assert best is not None and best.candidate_id == near
        assert best.tier is matching.core_matching.Tier.PROPOSED

    def person_matches(session: Session) -> None:
        matching.manual_match(
            session, expected_id=bill, posted_id=far, token=_token(session, bills.token_id)
        )

    stats: list[dict[str, int]] = []

    def run_pass(session: Session) -> None:
        stats.append(matching.run_matching(session))

    blocked, errors = _race(migrated_engine, person_matches, run_pass)
    assert not blocked, "the pass waited on the person's match"
    assert not errors, errors
    assert stats and stats[0]["proposed"] == 0
    assert _confirmed_per_line() == {far: 1}
    assert _stranded() == []


def test_a_carry_to_a_busy_successor_is_settled_by_the_next_pass(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Item 6: the feed voids a matched pending while another writer holds
    its posted successor's line. The feed never waits for it: the match is
    released with reason ``successor_busy`` (not ``successor_matched``, which
    says something else). The person's match was a decision, so the next
    pass settles the reopened bill against the successor — though the pair
    scores only in the review tier, where the pass would merely propose."""
    from purser.feed import reconcile

    bills = Bills()
    bill = bills.bill()
    pending = bills.bank(payee="Northwind Gas", status="pending")
    successor = bills.bank(payee="Northwind Gas")
    bills.manual_match(bill, pending)
    with _session() as session:
        clone_view = matching._load_tx(session, bill)
        scored = matching.core_matching.score(
            *matching._shared_perspective(clone_view, matching._load_tx(session, successor))
        )
        assert scored.tier is matching.core_matching.Tier.PROPOSED

    holder = _session()
    try:
        ledger.lock_rows(holder, [matching._load_tx(holder, successor)])
        with _session() as session:
            reconcile.void_pending(
                session,
                matching._load_tx(session, pending),
                successor=matching._load_tx(session, successor),
            )
            session.commit()
    finally:
        holder.rollback()
        holder.close()
    with _session() as session:
        (entry,) = session.execute(
            select(AuditLog).where(AuditLog.action == "match.unmatch")
        ).scalars()
        after = (entry.before_after or {})["after"]
        assert after["reason"] == "successor_busy"
        clone = uuid.UUID(after["recreated_expected_id"])
    assert _open_bills() == 1

    with _session() as session:
        stats = matching.run_matching(session)
        session.commit()
    assert stats["carried"] == 1 and stats["proposed"] == 0
    with _session() as session:
        settled = session.execute(
            select(Match).where(Match.expected_id == clone, Match.state == "confirmed")
        ).scalar_one()
        assert settled.posted_id == successor
    assert _open_bills() == 0
    assert _confirmed_per_line() == {successor: 1}
    with _session() as session:  # a second pass finds nothing more to settle
        assert matching.run_matching(session)["carried"] == 0


def test_two_requests_putting_one_pair_back_meet_on_the_lock(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Item 6: two undone rejections of one pair. Before: both read "no live
    match" before the chain lock, and the second failed on the one-live-match
    index (a 500). Now the expected and the line are locked before the
    re-check, so the second is refused in words (422)."""
    bills = Bills()
    bill, bank = bills.bill(), bills.bank()

    def propose(session: Session) -> None:
        matching.propose_pair(
            session,
            expected=matching._load_tx(session, bill),
            posted=matching._load_tx(session, bank),
            reason="returned",
            actor_token_id=None,
            via="test",
        )

    blocked, errors = _race(migrated_engine, propose, propose)
    assert blocked
    assert len(errors) == 1 and isinstance(errors[0], LedgerError), errors
    assert "another match since" in str(errors[0])
    with _session() as session:
        assert len(session.execute(select(Match.id)).all()) == 1


def test_the_categorize_pass_skips_a_row_another_writer_holds(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Item 5: the categorize pass holds the balance watermark after its
    first write, so it must never wait for a row — a person deciding a match
    on that row may need the watermark next (a hand entry's category), and
    the two would deadlock. It skips the row for its next pass."""
    from purser import categorize

    Bills()  # the account, its categories and a person's token
    with _session() as session:
        ledger.ensure_category_path(session, categorize.UNCATEGORIZED_EXPENSE, actor_token_id=None)
        # One posted row of the payee: memory's answer for the next (#1134).
        ledger.create_flat_transaction(
            session,
            account_ref=CHECKING,
            category_ref=BILLS,
            amount=AMOUNT,
            date=today(),
            payee_name="City Power",
            requested_status=core.Status.POSTED,
            origin=core.Origin.HUMAN,
            token=None,
        )
        row = ledger.create_flat_transaction(
            session,
            account_ref=CHECKING,
            category_ref=categorize.UNCATEGORIZED_EXPENSE,
            amount=AMOUNT,
            date=today(),
            payee_name="City Power",
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
            content_hash=f"lock-{uuid.uuid4().hex}",
        )
        session.commit()
        row_id = row.id

    def hold(session: Session) -> None:
        ledger.lock_rows(session, [matching._load_tx(session, row_id)])

    stats: list[dict[str, int]] = []

    def run_pass(session: Session) -> None:
        stats.append(categorize.run(session, token=None))

    blocked, errors = _race(migrated_engine, hold, run_pass)
    assert not blocked, "the categorize pass waited on a held row"
    assert not errors, errors
    assert stats[0]["deterministic"] == 0
    with _session() as session:  # the next pass categorizes it
        assert categorize.run(session, token=None)["deterministic"] == 1


def test_a_deadlock_answers_try_again_not_500() -> None:
    """Item 5: a request Postgres picks as a deadlock's (or a serialization
    failure's) victim wrote nothing: REST answers 409 and MCP a tool error,
    both saying to try again, never a 500 or the raw SQL."""
    import asyncio

    import psycopg
    from sqlalchemy.exc import OperationalError

    from purser.api.app import ltree_refusal_handler
    from purser.ledger import CONCURRENT_CONFLICT_MESSAGE, concurrent_conflict

    for orig in (
        psycopg.errors.DeadlockDetected("deadlock detected"),
        psycopg.errors.SerializationFailure("could not serialize access"),
    ):
        exc = OperationalError("UPDATE balance_watermark SET ...", {}, orig)
        assert concurrent_conflict(exc)
        response = asyncio.run(ltree_refusal_handler(None, exc))  # type: ignore[arg-type]
        assert response.status_code == 409
        assert b"try again" in bytes(response.body)
    other = OperationalError("SELECT 1", {}, psycopg.errors.QueryCanceled("canceled"))
    assert not concurrent_conflict(other)
    assert "try again" in CONCURRENT_CONFLICT_MESSAGE


@pytest.mark.parametrize(
    ("person_does", "voided"), [(core.Status.POSTED, 1), (core.Status.VOID, 0)]
)
def test_a_pending_posted_by_hand_during_the_feed_void_is_still_superseded(
    clean_db: None, migrated_engine: Engine, person_does: core.Status, voided: int
) -> None:
    """Round 6, item 1: a person posts an import pending P by hand
    (``POST /transactions/{id}/post``) while the sync voids it for its posted
    successor S. Before: the feed waited for P's line, re-read P as posted
    and left it, so P and S were both posted and the balance counted the
    money twice — and the reconciler still counted P as voided. Now only a
    row already void is left: a posted P is voided and superseded by S, and
    the count holds only rows actually voided."""
    from purser import balances
    from purser.feed import reconcile

    bills = Bills()
    pending = bills.bank(status="pending")
    # S lands before the race: creating it inside the feed's session would
    # wait on the balance watermark a person's void holds, and then the
    # reconciler would never see P as pending at all.
    successor = bills.bank()
    counted: list[int] = []

    def person(session: Session) -> None:
        ledger.transition_status(
            session, tx_id=pending, new_status=person_does, token=_token(session, bills.token_id)
        )

    def feed_reconciles(session: Session) -> None:
        counted.append(
            reconcile.reconcile_vanished_pendings(
                session,
                account=ledger.account_by_path(session, CHECKING),
                still_pending_hashes=set(),
                window_start=today() - timedelta(days=30),
            )
        )

    blocked, errors = _race(migrated_engine, person, feed_reconciles)
    assert blocked
    assert not errors, errors
    assert counted == [voided]
    with _session() as session:
        row = session.get(Transaction, pending)
        assert row is not None and row.status == "void"
        assert row.superseded_by == (successor if voided else None)
        account = ledger.account_by_path(session, CHECKING)
        assert balances.balance_asof(session, account.id, today()) == AMOUNT


def test_a_confirm_never_waits_for_an_open_matching_pass(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Round 6, item 2: a proposal E→X and a second review-tier row Y; the
    nightly pass is open, uncommitted. Before: the pass locked E before its
    read-only exit ("a live proposal already exists") and held it until the
    whole job committed, so a person's Accept waited for the job. Now the
    pass takes E only on a path that writes."""
    bills = Bills()
    bill = bills.bill()
    x = bills.bank(payee="Northwind Gas")
    bills.bank(payee="Northwind Gas", days=1)  # Y: the review tier too
    proposal = bills.propose(bill, x)
    stats: list[dict[str, int]] = []

    def run_pass(session: Session) -> None:
        stats.append(matching.run_matching(session))

    blocked, errors = _race(migrated_engine, run_pass, _confirm(bills.token_id, proposal))
    assert not blocked, "the confirm waited for the open matching pass"
    assert not errors, errors
    assert stats and stats[0]["proposed"] == 0
    with _session() as session:
        match = session.get(Match, proposal)
        assert match is not None and match.state == "confirmed"
    assert _confirmed_per_line() == {x: 1}


def test_a_manual_void_takes_the_watermark_after_the_match_row(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Round 6, item 4: a person voids a matched pending by hand while
    another writer holds the match row and will take the balance watermark
    next (level 3, then level 4: a decision on the match whose category
    write moves a balance). Before: ``transition_status`` marked the
    watermark dirty before ``settle_voided_pending`` waited for the match
    row, so the two closed a cycle and Postgres aborted one. Now the void
    takes the watermark after the settlement, in the stated order: it waits
    for the match row, then completes."""
    from purser import balances

    bills = Bills()
    bill = bills.bill()
    pending = bills.bank(status="pending")
    match_id = bills.manual_match(bill, pending)

    holder = _session()
    try:
        assert matching._lock_matches(holder, [match_id], state="confirmed")

        def person_voids() -> None:
            with _session() as session:
                ledger.transition_status(
                    session,
                    tx_id=pending,
                    new_status=core.Status.VOID,
                    token=_token(session, bills.token_id),
                )
                session.commit()

        thread, errors = _in_thread(person_voids)
        assert _wait_until_blocked_or_done(migrated_engine, thread)
        balances.mark_dirty(holder, today())  # deadlocked here before
        holder.commit()
    finally:
        holder.close()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert not errors, errors
    with _session() as session:
        match = session.get(Match, match_id)
        assert match is not None and match.state == "rejected"
    assert _stranded() == []
    assert _open_bills() == 1


def test_a_proposal_left_on_a_merged_original_is_swept_by_the_next_pass(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Round 6, item 4: the auto-link pass merges a bank row O that a
    proposal E→O names, while another writer holds that match row and then
    rolls back. The pass never waits (``skip_busy``), so the proposal stays
    on the void O: the expected gets no new proposal and drops out of the
    late count. The next pass withdraws a proposal whose bank row is void,
    so the expected is decided afresh."""
    bills = Bills()
    with _session() as session:
        ledger.create_account(
            session, name="Savings", type_="savings", path="assets.savings", actor_token_id=None
        )
        incoming = ledger.create_flat_transaction(
            session,
            account_ref="assets.savings",
            category_ref=BILLS,
            amount=-AMOUNT,
            date=today(),
            payee_name="Transfer from checking",
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
            content_hash=f"lock-{uuid.uuid4().hex}",
        )
        session.commit()
        incoming_id = incoming.id
    bill = bills.bill()
    outgoing = bills.bank()
    proposal = bills.propose(bill, outgoing)

    holder = _session()
    try:
        assert matching._lock_proposals(holder, [proposal])
        with _session() as session:
            matching._confirm_transfer_pair(
                session,
                outgoing=matching._load_tx(session, outgoing),
                incoming=matching._load_tx(session, incoming_id),
                token=None,
                origin=core.Origin.SYSTEM,
                action="transfer.auto_link",
                event_type="transfer.auto_linked",
                signal="name",
                skip_busy=True,
            )
            session.commit()
    finally:
        holder.rollback()  # the person's decision did not happen
        holder.close()
    with _session() as session:
        original = session.get(Transaction, outgoing)
        assert original is not None and original.status == "void"
        match = session.get(Match, proposal)
        assert match is not None and match.state == "proposed"  # left on the void row

    with _session() as session:
        matching.run_matching(session)
        session.commit()
    with _session() as session:
        match = session.get(Match, proposal)
        assert match is not None and match.state == "rejected"
        (entry,) = session.execute(
            select(AuditLog).where(AuditLog.action == "match.rescind")
        ).scalars()
        assert (entry.before_after or {})["after"]["reason"] == "bank_row_void"
        on_void = session.execute(
            select(Match.id)
            .join(Transaction, Transaction.id == Match.posted_id)
            .where(Match.state.in_(matching.LIVE_MATCH_STATES), Transaction.status == "void")
        ).all()
        assert on_void == []
        # Decided afresh, and due again: the merge the row went into is a
        # transfer, which is no fit for a flat bill (decision 222).
        live = session.execute(
            select(Match.id).where(
                Match.expected_id == bill, Match.state.in_(matching.LIVE_MATCH_STATES)
            )
        ).all()
        assert live == []
    assert _open_bills() == 1


# ---------------------------------------------------------------------------
# #803 meets the lock order: a void and a restore (voids.void, voids.restore)
# ---------------------------------------------------------------------------

# The lock order's levels, read from the SQL a session sends: the account
# rows a void takes first (decision 88), then the order at the head of
# ``purser/matching.py``.
ACCOUNTS, EXPECTED_ROW, BANK_LINE, MATCH_ROWS, WATERMARK = range(5)
# A restore's own void record (#918), between the accounts and the line.
VOID_RECORD = 5


class LockLog:
    """Every lock a session takes, in order, as (level, locked ids): row
    locks (``FOR UPDATE`` / ``FOR NO KEY UPDATE`` / ``FOR SHARE`` / ``FOR
    KEY SHARE``) by table, and the balance watermark's UPDATE. A transaction
    row is an expected row (level 1) when one of ``expected`` is among its
    ids, else a row of a bank line. Any other lock (another table, ``LOCK
    TABLE``, an advisory lock) lands in ``other``.

    It listens on the connection ``session``'s own transaction runs on, not
    on an engine (#971): a test that points the app at a scratch database
    clears ``purser.db``'s cached engine, so the ``migrated_engine`` fixture
    and the engine the work runs on can be two objects, and a listener on the
    first saw nothing. It records every statement synchronously as the
    session issues it, and leaving the block with none recorded fails: an
    empty log means the harness missed the work, never that the work took no
    lock."""

    def __init__(self, session: Session, expected: set[uuid.UUID]) -> None:
        self.session = session
        self.expected = {str(e) for e in expected}
        self.taken: list[tuple[int, frozenset[str]]] = []
        self.other: list[str] = []
        self.statements = 0
        self.connection: Any = None

    def _record(
        self, conn: object, cursor: object, statement: str, params: object, *_: object
    ) -> None:
        self.statements += 1
        sql = " ".join(statement.split())
        values: list[object] = (
            list(params.values())
            if isinstance(params, dict)
            else list(params)
            if isinstance(params, list | tuple)
            else []
        )
        ids = frozenset(str(v) for v in values if isinstance(v, uuid.UUID)) | frozenset(
            str(x)
            for v in values
            if isinstance(v, list | tuple)
            for x in v
            if isinstance(x, uuid.UUID)
        )
        if sql.startswith("UPDATE balance_watermark"):
            self.taken.append((WATERMARK, frozenset()))
            return
        upper = sql.upper()
        if upper.startswith("LOCK ") or "PG_ADVISORY" in upper or "PG_TRY_ADVISORY" in upper:
            self.other.append(sql[:80])
            return
        if not any(
            clause in upper
            for clause in (" FOR UPDATE", " FOR NO KEY UPDATE", " FOR SHARE", " FOR KEY SHARE")
        ):
            return
        table = sql.split(" FROM ", 1)[1].split()[0]
        if table == "accounts":
            self.taken.append((ACCOUNTS, ids))
        elif table == "transactions":
            self.taken.append((EXPECTED_ROW if ids & self.expected else BANK_LINE, ids))
        elif table == "matches":
            self.taken.append((MATCH_ROWS, ids))
        elif table == "transaction_voids":
            self.taken.append((VOID_RECORD, ids))
        elif table == "balance_watermark":  # the commit's consumer of the marks
            self.taken.append((WATERMARK, frozenset()))
        else:
            self.other.append(table)

    def __enter__(self) -> "LockLog":
        from sqlalchemy import event

        # The session's transaction begins here, on the connection its own
        # bind hands out now: every statement of the work runs on it.
        self.connection = self.session.connection()
        event.listen(self.connection, "before_cursor_execute", self._record)
        return self

    def __exit__(self, exc_type: object, *_: object) -> None:
        from sqlalchemy import event

        event.remove(self.connection, "before_cursor_execute", self._record)
        if exc_type is None:
            assert self.statements, (
                "LockLog recorded no statement: it is not listening on the connection the "
                "work ran on, so its lock log would be empty whatever the work locked"
            )

    def levels(self) -> list[int]:
        """The levels in the order first taken: a lock on rows the session
        already holds never waits, so it is no new step."""
        held: set[tuple[int, str]] = set()
        out: list[int] = []
        for level, ids in self.taken:
            new = {(level, i) for i in ids} - held if ids else {(level, "")} - held
            if not new:
                continue
            held |= new
            if not out or out[-1] != level:
                out.append(level)
        return out


def _void(
    token_id: uuid.UUID, tx_id: uuid.UUID, reason: str | None = None
) -> Callable[[Session], None]:
    from purser import voids

    def run(session: Session) -> None:
        voids.void(session, tx_id=tx_id, token=_token(session, token_id), reason=reason)

    return run


def _corrected_bank_row(bills: Bills) -> tuple[uuid.UUID, uuid.UUID]:
    """A posted bank row X and the replacement X' a person's category gave it."""
    x = bills.bank()
    with _session() as session:
        ledger.ensure_category_path(session, UTILITIES, actor_token_id=None)
        head = ledger.update_transaction(
            session, tx_id=x, token=_token(session, bills.token_id), category_ref=UTILITIES
        )
        session.commit()
        return x, head.id


def test_a_void_and_a_restore_take_their_locks_in_the_stated_order(
    clean_db: None, migrated_engine: Engine
) -> None:
    """#803 meets #824: a void and a restore lock the account rows first
    (decision 88), then keep the order at the head of ``matching``: a posted
    void and its restore lock the whole bank line (#918), then write a
    correction (the watermark last), and lock no expected and no match row;
    a restore reads its void record under lock between the accounts and the
    line (#918); a pending's void locks its line, then the match rows, and
    takes the watermark last."""
    from purser import voids

    bills = Bills()
    bill = bills.bill()
    _, head = _corrected_bank_row(bills)

    def logged(work: Callable[[Session], None]) -> list[int]:
        with _session() as session, LockLog(session, {bill}) as log:
            work(session)
            session.commit()
        assert log.other == [], log.other
        # Every row lock names its ids, so an expected row would be told apart.
        assert all(ids for level, ids in log.taken if level != WATERMARK), log.taken
        return log.levels()

    zero: list[uuid.UUID] = []

    def void_posted(session: Session) -> None:
        out = voids.void(
            session,
            tx_id=head,
            token=_token(session, bills.token_id),
            reason="information_only",
        )
        assert out.voided_id is not None
        zero.append(out.voided_id)

    assert logged(void_posted) == [ACCOUNTS, BANK_LINE, WATERMARK]

    def restore(session: Session) -> None:
        voids.restore(session, tx_id=zero[0], token=_token(session, bills.token_id))

    assert logged(restore) == [ACCOUNTS, VOID_RECORD, BANK_LINE, WATERMARK]

    pending = bills.bank(status="pending")
    bills.manual_match(bill, pending)
    assert logged(_void(bills.token_id, pending)) == [ACCOUNTS, BANK_LINE, MATCH_ROWS, WATERMARK]
    assert _stranded() == []
    assert _open_bills() == 1


def test_a_void_waits_for_a_match_decision_on_the_line_and_is_refused(
    clean_db: None, migrated_engine: Engine
) -> None:
    """A person matches a bill to the corrected original X while another
    voids its head X': the match decision holds the whole line, so the void
    waits, then reads the confirmed match and is refused with its remedy —
    never a zero head under a live settlement."""
    bills = Bills()
    bill = bills.bill()
    x, head = _corrected_bank_row(bills)

    def person_matches(session: Session) -> None:
        matching.manual_match(
            session, expected_id=bill, posted_id=x, token=_token(session, bills.token_id)
        )

    blocked, errors = _race(
        migrated_engine, person_matches, _void(bills.token_id, head, reason="information_only")
    )
    assert blocked
    assert len(errors) == 1 and isinstance(errors[0], LedgerError), errors
    assert "unmatch match" in str(errors[0])
    assert _confirmed_per_line() == {x: 1}
    with _session() as session:
        assert session.execute(text("SELECT count(*) FROM transaction_voids")).scalar_one() == 0


def test_a_match_decision_waits_for_a_void_on_the_line_and_is_refused(
    clean_db: None, migrated_engine: Engine
) -> None:
    """The other way round: the void holds the head when a person matches a
    bill to the original X. The match waits for the head, then finds the
    line voided: the bill stays open, settled by nothing."""
    bills = Bills()
    bill = bills.bill()
    x, head = _corrected_bank_row(bills)

    blocked, errors = _race(
        migrated_engine,
        _void(bills.token_id, head, reason="information_only"),
        _second_matches_by(bills.token_id, bill, x),
    )
    assert blocked
    assert len(errors) == 1 and isinstance(errors[0], LedgerError), errors
    assert _confirmed_per_line() == {}
    assert _open_bills() == 1
    assert _stranded() == []


def _second_matches_by(
    token_id: uuid.UUID, expected: uuid.UUID, posted: uuid.UUID
) -> Callable[[Session], None]:
    def run(session: Session) -> None:
        matching.manual_match(
            session, expected_id=expected, posted_id=posted, token=_token(session, token_id)
        )

    return run


def test_a_pending_void_from_the_api_waits_for_the_match_row_without_a_cycle(
    clean_db: None, migrated_engine: Engine
) -> None:
    """Round 6 item 4's race through the whole #803 path (``voids.void``:
    the account rows and the pending row first): another writer holds the
    match row and takes the watermark next. The void waits for the match
    row and completes; no cycle, the bill due again."""
    from purser import balances

    bills = Bills()
    bill = bills.bill()
    pending = bills.bank(status="pending")
    match_id = bills.manual_match(bill, pending)

    holder = _session()
    try:
        assert matching._lock_matches(holder, [match_id], state="confirmed")

        def person_voids() -> None:
            with _session() as session:
                _void(bills.token_id, pending)(session)
                session.commit()

        thread, errors = _in_thread(person_voids)
        assert _wait_until_blocked_or_done(migrated_engine, thread)
        balances.mark_dirty(holder, today())
        holder.commit()
    finally:
        holder.close()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert not errors, errors
    with _session() as session:
        match = session.get(Match, match_id)
        assert match is not None and match.state == "rejected"
    assert _stranded() == []
    assert _open_bills() == 1
