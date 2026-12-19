"""Voids against concurrent restores and matches (issue #918, decision 174).

Two requests at once on one bank line: a restore of a voided pending twice,
a posted row voided twice, and a void racing a match of the same corrected
line. Each race holds the first writer's transaction open, starts the second
on a thread, waits until Postgres reports it blocked on a lock (an observed
state, never a sleep), then commits the first. The second must be refused in
words, not land beside the first or fail with a database error. Also: a
match naming the MIDDLE row of a voided line, and a proposal on a voided
line. All data is synthetic.
"""

import threading
import time
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from purser import db, matching, voids
from purser.core import matching as core_matching
from purser.ledger import LedgerError
from purser.models import ApiToken, Match, Transaction, TransactionVoid
from tests import bank_text
from tests.conftest import today
from tests.revision_rows import live_revision_id


def _setup(client: TestClient) -> None:
    resp = client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    )
    assert resp.status_code in (200, 201), resp.text
    for path, name in (("expenses.dining", "Dining"), ("expenses.groceries", "Groceries")):
        resp = client.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )
        assert resp.status_code in (200, 201), resp.text


def _tx(client: TestClient, amount: str, status: str, description: str) -> uuid.UUID:
    resp = bank_text.post(
        client,
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.dining",
            "amount": amount,
            "date": today().isoformat(),
            "description": description,
            "status": status,
        },
    )
    assert resp.status_code in (200, 201), resp.text
    return uuid.UUID(resp.json()["id"])


def _recategorize(client: TestClient, tx_id: uuid.UUID, category: str) -> uuid.UUID:
    """A correction (reversal plus replacement): the line's new head."""
    resp = client.patch(f"/transactions/{tx_id}", json={"category": category})
    assert resp.status_code == 200, resp.text
    return uuid.UUID(resp.json()["id"])


def _token_id() -> uuid.UUID:
    with db.get_sessionmaker()() as session:
        return session.execute(select(ApiToken.id).limit(1)).scalar_one()


def _live_copies(description: str) -> list[uuid.UUID]:
    """Live pending or posted rows carrying ``description`` that nothing
    corrected."""
    with db.get_sessionmaker()() as session:
        corrected = select(Transaction.reverses_id).where(Transaction.reverses_id.is_not(None))
        rows = session.execute(
            select(Transaction).where(
                Transaction.status.in_(["pending", "posted"]),
                Transaction.superseded_by.is_(None),
                Transaction.id.not_in(corrected),
            )
        ).scalars()
        return [t.id for t in rows if t.description == description]


# How long a race may take to reach its observed state on a loaded CI runner
# (#971): generous, since passing never waits for it; it only turns a hang
# into a failure.
DEADLINE_SECONDS = 120


def _blocked_on_a_lock_or_done(done: threading.Event) -> bool:
    """Wait until some connection to the test database waits for a lock
    (True) or ``done`` is set (False): an observed state, not a timing
    guess. The deadline only turns a hang into a failure."""
    deadline = time.monotonic() + DEADLINE_SECONDS
    query = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE wait_event_type = 'Lock' AND datname = current_database()"
    )
    with db.get_engine().connect() as conn:
        while time.monotonic() < deadline:
            waiting = conn.execute(query).scalar_one()
            conn.rollback()  # pg_stat_activity is read once per transaction
            if waiting:
                return True
            if done.wait(0.01):
                return False
    raise AssertionError(
        f"neither blocked on a lock nor finished within {DEADLINE_SECONDS} seconds"
    )


def _race(
    first: Callable[[Session, ApiToken], Any], second: Callable[[Session, ApiToken], Any]
) -> tuple[Any, dict[str, Any]]:
    """``first`` runs in a session left open; ``second`` starts on a thread
    and must block on a lock ``first`` holds; then ``first`` commits.
    Returns what ``first`` returned and ``second``'s outcome."""
    token_id = _token_id()
    maker = db.get_sessionmaker()
    a = maker()
    out: dict[str, Any] = {}
    done = threading.Event()

    def contender() -> None:
        with maker() as b:
            try:
                out["result"] = second(b, b.get(ApiToken, token_id))
                b.commit()
            except Exception as exc:  # the outcome is the test's assertion
                b.rollback()
                out["error"] = exc
            finally:
                done.set()

    try:
        result = first(a, a.get(ApiToken, token_id))
        a.flush()
        thread = threading.Thread(target=contender, daemon=True)
        thread.start()
        out["blocked"] = _blocked_on_a_lock_or_done(done)
        a.commit()
    finally:
        a.close()
    thread.join(DEADLINE_SECONDS)
    assert done.is_set(), "the second request never finished"
    return result, out


class TestRestoreTwiceAtOnce:
    def test_a_hand_entered_pending_comes_back_once(self, admin_client: TestClient) -> None:
        _setup(admin_client)
        pending = _tx(admin_client, "-41.37", "pending", "RACE-PENDING")
        assert admin_client.post(f"/transactions/{pending}/void", json={}).status_code == 200

        def restore(s: Session, tok: ApiToken) -> Any:
            return voids.restore(s, tx_id=pending, token=tok)

        first, second = _race(restore, restore)
        assert second["blocked"], "the second restore did not wait for the first"
        assert isinstance(second.get("error"), LedgerError), second
        assert "already restored" in str(second["error"])
        assert _live_copies("RACE-PENDING") == [first.restored_id]
        with db.get_sessionmaker()() as session:
            original = session.get(Transaction, pending)
            assert original is not None and original.superseded_by == first.restored_id

    def test_a_bank_pending_is_refused_in_words_not_by_the_index(
        self, admin_client: TestClient
    ) -> None:
        _setup(admin_client)
        pending = _tx(admin_client, "-52.19", "pending", "RACE-HASHED")
        with db.get_engine().begin() as conn:
            conn.execute(
                text("UPDATE transactions SET content_hash = :h, origin = 'import' WHERE id = :i"),
                {"h": f"race-{uuid.uuid4().hex}", "i": pending},
            )
        assert admin_client.post(f"/transactions/{pending}/void", json={}).status_code == 200

        def restore(s: Session, tok: ApiToken) -> Any:
            return voids.restore(s, tx_id=pending, token=tok)

        first, second = _race(restore, restore)
        assert second["blocked"]
        # Not an IntegrityError on transactions_content_hash_uniq (a 500).
        assert isinstance(second.get("error"), LedgerError), second
        assert "already restored" in str(second["error"])
        assert _live_copies("RACE-HASHED") == [first.restored_id]


class TestVoidTwiceAtOnce:
    def test_the_second_void_of_a_posted_row_says_it_is_voided(
        self, admin_client: TestClient
    ) -> None:
        _setup(admin_client)
        row = _tx(admin_client, "-63.07", "posted", "RACE-VOID")

        def void(s: Session, tok: ApiToken) -> Any:
            return voids.void(s, tx_id=row, token=tok, reason="information_only")

        _first, second = _race(void, void)
        assert second["blocked"]
        assert isinstance(second.get("error"), LedgerError), second
        assert "already voided" in str(second["error"])
        with db.get_sessionmaker()() as session:
            assert len(session.execute(select(TransactionVoid.id)).all()) == 1


def _corrected_line(client: TestClient, description: str) -> tuple[uuid.UUID, uuid.UUID]:
    """A posted row a rule or a person recategorized once: (the bank's row,
    the head that stands for it now)."""
    original = _tx(client, "-88.42", "posted", description)
    stable = _recategorize(client, original, "expenses.groceries")
    assert stable == original
    return original, uuid.UUID(live_revision_id(stable))


def _bill(client: TestClient, description: str) -> uuid.UUID:
    return _tx(client, "-88.42", "expected", description)


class TestVoidAgainstAMatchOfTheSameLine:
    """The void locks every row of the line, its first row first, as the
    match does: whichever names which row, one waits for the other."""

    def test_a_void_waits_for_a_match_on_the_bank_row_and_is_refused(
        self, admin_client: TestClient
    ) -> None:
        _setup(admin_client)
        original, head = _corrected_line(admin_client, "RACE-MATCH")
        bill = _bill(admin_client, "RACE-BILL")

        def match(s: Session, tok: ApiToken) -> Any:
            return matching.manual_match(s, expected_id=bill, posted_id=original, token=tok)

        def void(s: Session, tok: ApiToken) -> Any:
            return voids.void(s, tx_id=head, token=tok, reason="information_only")

        confirmed, second = _race(match, void)
        assert second["blocked"], "the void did not wait for the match"
        assert isinstance(second.get("error"), LedgerError), second
        assert f"unmatch match {confirmed.id}" in str(second["error"])
        with db.get_sessionmaker()() as session:
            assert session.execute(select(TransactionVoid.id)).first() is None

    def test_a_match_on_the_bank_row_waits_for_a_void_and_is_refused(
        self, admin_client: TestClient
    ) -> None:
        _setup(admin_client)
        original, head = _corrected_line(admin_client, "RACE-VOIDFIRST")
        bill = _bill(admin_client, "RACE-BILL")

        def void(s: Session, tok: ApiToken) -> Any:
            return voids.void(s, tx_id=head, token=tok, reason="information_only")

        def match(s: Session, tok: ApiToken) -> Any:
            return matching.manual_match(s, expected_id=bill, posted_id=original, token=tok)

        _outcome, second = _race(void, match)
        assert second["blocked"], "the match did not wait for the void"
        assert isinstance(second.get("error"), LedgerError), second
        assert "voided and settles nothing" in str(second["error"])
        with db.get_sessionmaker()() as session:
            assert session.execute(select(Match.id)).first() is None
            expected = session.get(Transaction, bill)
            assert expected is not None and expected.status == "pending"


class TestEveryRowOfAVoidedLine:
    def test_no_row_of_a_twice_corrected_voided_line_settles_a_bill(
        self, admin_client: TestClient
    ) -> None:
        """original <- h1 <- h2 <- zero: the middle row h1 is neither the
        zero head, the voided row nor the bank's row, and settles nothing
        either."""
        c = admin_client
        _setup(c)
        original = _tx(c, "-88.42", "posted", "MID-ROW")
        h1 = _recategorize(c, original, "expenses.groceries")
        h2 = _recategorize(c, h1, "expenses.dining")
        resp = c.post(f"/transactions/{h2}/void", json={"reason": "information_only"})
        assert resp.status_code == 200, resp.text
        zero = resp.json()["voided_id"]
        for label, row in (("zero", zero), ("h2", h2), ("original", original), ("h1", h1)):
            bill = _bill(c, f"MID-BILL-{label}")
            resp = c.post("/matching/match", json={"expected_id": str(bill), "posted_id": str(row)})
            assert resp.status_code == 422, (label, resp.text)
            assert "settles nothing" in resp.text, (label, resp.text)

    @pytest.mark.parametrize("named", ["original", "head"])
    def test_a_voided_line_is_never_proposed(self, admin_client: TestClient, named: str) -> None:
        """A proposal settles its expected in the forecast (decision 76):
        re-opening a rejected pair on a line voided since is refused."""
        _setup(admin_client)
        original, head = _corrected_line(admin_client, "PROPOSE-ROW")
        bill = _bill(admin_client, "PROPOSE-BILL")
        resp = admin_client.post(f"/transactions/{head}/void", json={"reason": "information_only"})
        assert resp.status_code == 200, resp.text
        posted_id = original if named == "original" else head
        with (
            db.get_sessionmaker()() as session,
            pytest.raises(LedgerError, match="settles nothing"),
        ):
            matching.propose_pair(
                session,
                expected=matching._load_tx(session, bill),
                posted=matching._load_tx(session, posted_id),
                reason="returned",
                actor_token_id=None,
                via="test",
            )


class TestTheMatcherPass:
    def test_a_line_voided_after_the_candidate_read_is_skipped(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pass read its candidates, then a void of one candidate's line
        committed before the pass locked it: that bill is skipped (the next
        pass reads the void) and the pass goes on to settle the next bill,
        instead of aborting on the refusal."""
        _setup(admin_client)
        original, head = _corrected_line(admin_client, "PASS-VOIDED")
        clean = _tx(admin_client, "-88.42", "posted", "PASS-CLEAN")
        first, second = _bill(admin_client, "PASS-BILL-1"), _bill(admin_client, "PASS-BILL-2")
        resp = admin_client.post(f"/transactions/{head}/void", json={"reason": "information_only"})
        assert resp.status_code == 200, resp.text
        # The candidates as the pass read them before the void landed.
        read = {first: original, second: clean}

        def stale_best(
            session: Session, expected: Transaction, claimed: Any, **_: Any
        ) -> core_matching.Scored:
            return core_matching.Scored(
                expected_id=expected.id,
                candidate_id=read[expected.id],
                score=1.0,
                variance=Decimal(0),
                tier=core_matching.Tier.AUTO,
            )

        # The bills are rows no schedule made: their decision is the entry
        # rule's (decision 222).
        monkeypatch.setattr(matching, "_best_for_entry", stale_best)
        with db.get_sessionmaker()() as session:
            stats = matching.run_matching(session)
            session.commit()
        assert stats["auto_matched"] == 1, stats
        with db.get_sessionmaker()() as session:
            matches = session.execute(select(Match.expected_id, Match.posted_id)).all()
            assert [(m.expected_id, m.posted_id) for m in matches] == [(second, clean)]
            bill = session.get(Transaction, first)
            assert bill is not None and bill.status == "pending"
