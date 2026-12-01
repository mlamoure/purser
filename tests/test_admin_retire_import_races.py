"""A writer that meets the apply of a removal (issue #922).

The apply of ``purge-retired-rows`` and ``withdraw-reconciliation`` plans
under its locks and then deletes. A correction locks only the row it
corrects, so with the account locks alone one could land between the plan
and the delete; the delete then cut its reversal loose and committed, and
the ledger kept a reversal and a replacement for a row that no longer
existed. The apply now shuts every other writer out of the ledger before it
plans for the last time, refuses in words when it cannot, and checks that
the delete cuts exactly the links the plan expects.

The races are deterministic: the second writer runs on a thread and the test
waits until ``pg_stat_activity`` shows a backend waiting on a lock (or the
thread finished), never on a timer; the deadlines only turn a hang into a
failure. All data is synthetic.
"""

import threading
import time
import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

import purser.db
from purser import ledger
from purser.admin import removal, retired_rows
from purser.admin.feed_repair import RepairRefused
from purser.core import ledger as core
from purser.db import get_sessionmaker
from purser.ledger import RowChanged
from tests.conftest import today
from tests.test_admin_retire_import import (
    CARD,
    CHECKING,
    FUEL,
    SAVINGS,
    _balance,
    _batch,
    _exists,
    _ledger_is_sound,
    _ledger_rows,
    _plan,
    _purge,
    _reconcile,
    _token,
    _withdraw,
    _world,
)


@pytest.fixture
def world(clean_db: None) -> uuid.UUID:
    return _world()


def _blocked_on_a_lock_or_done(done: threading.Event) -> bool:
    """Wait until some connection to the test database waits for a lock
    (True) or ``done`` is set (False)."""
    deadline = time.monotonic() + 30
    query = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE wait_event_type = 'Lock' AND datname = current_database()"
    )
    with purser.db.get_engine().connect() as conn:
        while time.monotonic() < deadline:
            waiting = conn.execute(query).scalar_one()
            conn.rollback()  # pg_stat_activity is read once per transaction
            if waiting:
                return True
            if done.wait(0.01):
                return False
    raise AssertionError("neither blocked on a lock nor finished within 30 seconds")


def _correct_in_thread(
    token_id: uuid.UUID, tx_id: uuid.UUID
) -> tuple[threading.Thread, dict[str, Any]]:
    """A person recategorizes ``tx_id`` from another session, as serve would."""
    out: dict[str, Any] = {"done": threading.Event()}

    def run() -> None:
        try:
            with get_sessionmaker()() as other:
                other.execute(text("SET lock_timeout = '30s'"))
                try:
                    replacement = ledger.update_transaction(
                        other, tx_id=tx_id, token=_token(other, token_id), category_ref=FUEL
                    )
                    other.commit()
                    out["replacement"] = replacement.id
                except Exception as exc:
                    other.rollback()
                    out["error"] = exc
        finally:
            out["done"].set()

    thread = threading.Thread(target=run)
    thread.start()
    return thread, out


def _race_at_the_delete(
    monkeypatch: pytest.MonkeyPatch, token_id: uuid.UUID, tx_id: uuid.UUID
) -> dict[str, Any]:
    """When the apply reaches the delete (its plan made under its locks), a
    person corrects ``tx_id``; the apply goes on once that write is waiting
    for it or has finished."""
    original = removal.guarded_delete
    seen: dict[str, Any] = {}

    def racing(session: Any, doomed: list[uuid.UUID]) -> dict[str, int]:
        thread, out = _correct_in_thread(token_id, tx_id)
        seen["thread"], seen["out"] = thread, out
        seen["waited"] = _blocked_on_a_lock_or_done(out["done"])
        return original(session, doomed)

    monkeypatch.setattr(removal, "guarded_delete", racing)
    return seen


def _finish(seen: dict[str, Any]) -> dict[str, Any]:
    seen["thread"].join(30)
    assert not seen["thread"].is_alive()
    return dict(seen["out"])


class TestACorrectionDuringTheApply:
    def test_it_waits_for_the_purge_and_finds_its_row_gone(
        self, world: uuid.UUID, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = _ledger_rows()
        stamp, (seed,) = _batch([(CHECKING, "-40.00", 30)])
        seen = _race_at_the_delete(monkeypatch, world, seed)

        summary = _purge([stamp])
        out = _finish(seen)

        assert seen["waited"], "the correction was not held back by the apply"
        assert summary["transactions_deleted"] == 1 and summary["lineage_nulled"] == 0
        assert "replacement" not in out
        assert isinstance(out["error"], RowChanged)
        assert "no longer exists" in str(out["error"])
        # No reversal or replacement outlives the row they corrected.
        assert _ledger_rows() == before
        _ledger_is_sound()

    def test_it_waits_for_a_withdrawal_and_finds_its_row_gone(
        self, world: uuid.UUID, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _batch([(CARD, "-200.00", 40)], origin=core.Origin.HUMAN)
        before = _ledger_rows()
        adjustment = _reconcile(world, CARD, 10, "-50.00")
        assert adjustment is not None
        seen = _race_at_the_delete(monkeypatch, world, adjustment)

        summary = _withdraw(10)
        out = _finish(seen)

        assert seen["waited"], "the correction was not held back by the apply"
        assert summary["transactions_deleted"] == 1
        assert "replacement" not in out and isinstance(out["error"], RowChanged)
        assert _ledger_rows() == before
        _ledger_is_sound()


class TestTheApplyKeepsToItsPlan:
    def test_the_delete_refuses_a_link_the_plan_did_not_list(self, world: uuid.UUID) -> None:
        """Belt and braces: should anything write a correction of a planned
        row after the plan (here the apply's own session, which the locks
        cannot shut out), the delete refuses before cutting it loose."""
        stamp, (seed,) = _batch([(CHECKING, "-40.00", 30)])
        with get_sessionmaker()() as session:
            account = retired_rows.resolve_account(session, CHECKING)
            plan = removal.lock_and_plan(
                session, lambda: retired_rows.plan_purge(session, account, [stamp]).removal
            )
            ledger.update_transaction(
                session, tx_id=seed, token=_token(session, world), category_ref=FUEL
            )
            with pytest.raises(removal.RemovalRefused, match="the plan did not list"):
                removal.execute_removal(session, plan)
            session.rollback()
        assert _exists(seed)
        assert _balance(CHECKING) == Decimal("-40.00")


class TestWritersHoldingTheLedger:
    def test_the_apply_refuses_in_words_when_writers_keep_it_busy(
        self, world: uuid.UUID, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stamp, (seed,) = _batch([(CHECKING, "-40.00", 30)])
        monkeypatch.setattr(removal, "LOCK_DEADLINE_SECONDS", 0.3, raising=False)
        with get_sessionmaker()() as writer:
            # A write on another account, not yet committed (a sync, an edit).
            ledger.create_flat_transaction(
                writer,
                account_ref=SAVINGS,
                category_ref=FUEL,
                amount=Decimal("-5.00"),
                date=today(),
                requested_status=core.Status.POSTED,
                token=None,
            )
            writer.flush()
            with get_sessionmaker()() as session:
                # On a build that waits instead, fail rather than hang.
                session.execute(text("SET lock_timeout = '5s'"))
                account = retired_rows.resolve_account(session, CHECKING)
                with pytest.raises(RepairRefused, match="kept the ledger busy"):
                    retired_rows.execute_purge(
                        session, account, [stamp], unlink=False, actor_token_id=None
                    )
                session.rollback()
            writer.commit()
        assert _exists(seed)
        assert _purge([stamp])["transactions_deleted"] == 1

    def test_a_correction_committed_while_it_waits_is_in_the_plan(
        self, world: uuid.UUID, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A person's correction holds the ledger when the apply asks for it;
        it commits while the apply waits. The apply then plans again, finds
        the correction, and refuses: it no longer equals what was shown."""
        stamp, (seed,) = _batch([(CHECKING, "-40.00", 30)])
        previewed = _plan([stamp]).counts()
        writer = get_sessionmaker()()
        ledger.update_transaction(
            writer, tx_id=seed, token=_token(writer, world), category_ref=FUEL
        )
        writer.flush()
        pauses: list[float] = []

        def pause(seconds: float) -> None:
            if not pauses:
                writer.commit()
            pauses.append(seconds)

        monkeypatch.setattr(removal, "_pause", pause, raising=False)
        try:
            with get_sessionmaker()() as session:
                session.execute(text("SET lock_timeout = '5s'"))
                account = retired_rows.resolve_account(session, CHECKING)
                with pytest.raises(RepairRefused, match="changed since the preview"):
                    retired_rows.execute_purge(
                        session,
                        account,
                        [stamp],
                        unlink=False,
                        include_corrections=True,
                        actor_token_id=None,
                        previewed=previewed,
                    )
                session.rollback()
        finally:
            writer.close()
        assert pauses, "the apply did not wait for the writer"
        assert _exists(seed)
        summary = _purge([stamp], include_corrections=True)
        assert summary["transactions_deleted"] == 3 and summary["lineage_nulled"] == 0
        _ledger_is_sound()
