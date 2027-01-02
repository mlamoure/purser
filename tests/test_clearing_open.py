"""The not-cleared set is read from the sides that are not settled (#1432).

``clearing_open`` (migration 0149) holds the register sides that can still be
in an account's not-cleared set; ``clearing_open.settle`` takes the settled
ones out and triggers put one back when anything its clearing is read from
changes. Checked here: the answer is the one every live side gives, each write
the migration names reopens the sides it can change (the row's own and those
of the rows its bank line lives on in), and ``settle`` neither drops a side a
write reopened while it read nor waits for a writer. Synthetic data only.
"""

import threading
import time
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
import structlog
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from purser import audit, clearing, clearing_open, clock, crypto, db, ledger, networth
from purser.models import (
    Account,
    ClearedMark,
    ClearingOpen,
    Connection,
    Event,
    Match,
    Posting,
    RawFetch,
    Transaction,
)
from tests.conftest import today
from tests.register_scale_seed import _category, seed


def _versions(session: Session) -> dict[clearing.SideKey, int]:
    return {
        (row_id, account_id): version
        for row_id, account_id, version in session.execute(
            select(ClearingOpen.transaction_id, ClearingOpen.account_id, ClearingOpen.version)
        )
    }


def _open(session: Session) -> set[clearing.SideKey]:
    return set(_versions(session))


def _every_row(account_ids: Any) -> Any:
    """``rows_on`` as if no side were ever settled."""
    return select(Posting.transaction_id).where(Posting.account_id.in_(list(account_ids)))


def test_a_settled_ledger_reads_few_rows_and_answers_the_same(
    clean_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    with db.get_sessionmaker()() as session:
        seed(session, big=600, mid=200, others=2, small=40, fetches_per_day=1)
    assert clearing_open.settle() > 500
    with db.get_sessionmaker()() as session:
        accounts = [
            a
            for a in session.scalars(select(Account).where(Account.connection_id.is_not(None)))
            if clearing.synced_account(a)
        ]
        left = _open(session)
        found = clearing.balance_sides(session, accounts, clock.ledger_today())
        assert found
        # What is left open is the set itself, not the history.
        assert left == found.keys()
        monkeypatch.setattr(clearing_open, "rows_on", _every_row)
        assert clearing.balance_sides(session, accounts, clock.ledger_today()) == found
    # Reading every side again finds the same ones settled.
    networth.materialize_job()
    with db.get_sessionmaker()() as session:
        assert _open(session) == left


class World:
    """Two fed accounts whose every side is settled: a posted bank row, one
    corrected once, a transfer two void bank rows were merged into, and a
    row of a person's they marked cleared. Written as rows, not through the
    services: the triggers answer for any writer."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.connection = Connection(provider="simplefin", status="active")
        session.add(self.connection)
        session.flush()
        fetch = RawFetch(
            connection_id=self.connection.id,
            content_hash=uuid.uuid4().hex,
            payload_enc=crypto.encrypt("{}"),
            source="simplefin",
        )
        session.add(fetch)
        self.a, self.b = (
            ledger.create_account(
                session,
                name=f"Synthetic {n}",
                type_="checking",
                path=f"assets.synthetic_{n}",
                connection_id=self.connection.id,
                external_id=f"SYN-{n}",
                actor_token_id=None,
            )
            for n in ("one", "two")
        )
        self.category = _category(session, "expenses.uncategorized", "category_expense")
        session.flush()
        self.fetch_id = fetch.id
        self.bank = self.row([(self.a, -10)])
        self.original = self.row([(self.a, -20)])
        reversal = self.row(
            [(self.a, 20)], fetch=False, reverses_id=self.original.id, is_reversal=True
        )
        self.corrected = self.row([(self.a, -20)], fetch=False, reverses_id=reversal.id)
        self.transfer = self.row([(self.a, -30), (self.b, 30)], fetch=False, origin="system")
        self.out = self.row([(self.a, -30)], status="void", superseded_by=self.transfer.id)
        self.into = self.row([(self.b, 30)], status="void", superseded_by=self.transfer.id)
        session.add(
            Event(
                type="transfer.confirmed",
                entity_type="transaction",
                entity_id=self.transfer.id,
                payload={
                    "outgoing_id": str(self.out.id),
                    "outgoing_status": "posted",
                    "incoming_id": str(self.into.id),
                    "incoming_status": "posted",
                },
            )
        )
        self.marked = self.row([(self.a, -40)], fetch=False, origin="human")
        session.add(
            ClearedMark(stable_id=self.marked.stable_id, account_id=self.a.id, marked_on=today())
        )
        session.flush()

    def row(self, legs: list[tuple[Account, int]], *, fetch: bool = True, **kw: Any) -> Transaction:
        tx = Transaction(
            **{
                "date": today(),
                "status": "posted",
                "origin": "import",
                "source_fetch_id": self.fetch_id if fetch else None,
                "content_hash": uuid.uuid4().hex if fetch else None,
                **kw,
            }
        )
        self.session.add(tx)
        self.session.flush()
        total = sum(amount for _, amount in legs)
        booked = [*legs, (self.category, -total)] if total else legs
        for account, amount in booked:
            self.session.add(
                Posting(
                    transaction_id=tx.id,
                    account_id=account.id,
                    amount=Decimal(amount),
                    currency="USD",
                )
            )
        self.session.flush()
        return tx

    def posted_event(self, tx: Transaction) -> None:
        self.session.add(
            Event(
                type="transaction.posted",
                entity_type="transaction",
                entity_id=tx.id,
                payload={"transaction_id": str(tx.id)},
            )
        )

    def sql(self, statement: str, **params: Any) -> None:
        self.session.flush()
        self.session.execute(text(statement), params)

    def sides(self, *names: str) -> set[clearing.SideKey]:
        rows = {
            "bank": [(self.bank.id, self.a.id)],
            "corrected": [(self.corrected.id, self.a.id)],
            "transfer": [(self.transfer.id, self.a.id), (self.transfer.id, self.b.id)],
            "marked": [(self.marked.id, self.a.id)],
        }
        return {side for name in names for side in rows[name]}


def _match(w: World) -> None:
    w.session.add(Match(expected_id=w.out.id, posted_id=w.transfer.id, score=1, state="rejected"))


def _leave(w: World) -> None:
    w.sql("UPDATE transactions SET superseded_by = NULL WHERE id = :i", i=w.out.id)


def _delete_child(w: World) -> None:
    w.sql("DELETE FROM postings WHERE transaction_id = :i", i=w.out.id)
    w.sql("DELETE FROM clearing_open")
    w.sql("DELETE FROM transactions WHERE id = :i", i=w.out.id)


def _convert_audit(w: World) -> None:
    audit.record(
        w.session,
        actor_token_id=None,
        action="transfer.convert",
        entity_type="transaction",
        entity_id=w.bank.id,
        before={},
        after={},
    )


def _new_bank_link(w: World) -> None:
    w.connection_two = Connection(provider="simplefin", status="active")
    w.session.add(w.connection_two)
    w.session.flush()
    w.sql("UPDATE accounts SET connection_id = :c WHERE id = :i", c=w.connection_two.id, i=w.b.id)


def _b_is_virtual(w: World, virtual: bool) -> None:
    w.sql("UPDATE accounts SET is_virtual = :v WHERE id = :i", v=virtual, i=w.b.id)


def _nothing(w: World) -> None:
    pass


Write = Callable[[World], None]
LEG = "(SELECT id FROM postings WHERE transaction_id = :t AND account_id = :a)"

# One case per write migration 0149 names: (the row it leaves behind first,
# the write, the settled sides it reopens).
WRITES: dict[str, tuple[Write, Write, tuple[str, ...]]] = {
    "transactions insert": (
        _nothing,
        lambda w: w.session.add(
            Transaction(date=today(), status="void", origin="import", superseded_by=w.transfer.id)
        ),
        ("transfer",),
    ),
    "transactions update": (_nothing, _leave, ("transfer",)),
    "transactions delete": (_nothing, _delete_child, ("transfer",)),
    "postings insert": (
        _nothing,
        lambda w: w.session.add(
            Posting(transaction_id=w.out.id, account_id=w.b.id, amount=Decimal(1), currency="USD")
        ),
        ("transfer",),
    ),
    "postings update": (
        _nothing,
        lambda w: w.sql(
            f"UPDATE postings SET account_id = :b WHERE id = {LEG}",
            b=w.b.id,
            t=w.out.id,
            a=w.a.id,
        ),
        ("transfer",),
    ),
    "postings delete": (
        _nothing,
        lambda w: w.sql(f"DELETE FROM postings WHERE id = {LEG}", t=w.out.id, a=w.a.id),
        ("transfer",),
    ),
    "events insert, on the row": (_nothing, lambda w: w.posted_event(w.bank), ("bank",)),
    "events insert, on the row it corrected": (
        _nothing,
        lambda w: w.posted_event(w.original),
        ("corrected",),
    ),
    "events delete": (
        _nothing,
        lambda w: w.sql("DELETE FROM events WHERE type = 'transfer.confirmed'"),
        ("transfer",),
    ),
    "matches insert": (_nothing, _match, ("transfer",)),
    "matches delete": (_match, lambda w: w.sql("DELETE FROM matches"), ("transfer",)),
    "matches update": (
        _match,
        lambda w: w.sql("UPDATE matches SET posted_id = :p", p=w.bank.id),
        ("transfer", "bank"),
    ),
    "cleared_marks delete": (
        _nothing,
        lambda w: w.sql("DELETE FROM cleared_marks"),
        ("marked",),
    ),
    "audit_log delete": (
        _convert_audit,
        lambda w: w.sql("DELETE FROM audit_log WHERE action = 'transfer.convert'"),
        ("bank",),
    ),
    "accounts connection_id": (_nothing, _new_bank_link, ("transfer",)),
    # No service changes it on an account that exists.
    "accounts is_virtual": (
        lambda w: _b_is_virtual(w, True),
        lambda w: _b_is_virtual(w, False),
        ("transfer",),
    ),
}


@pytest.fixture
def world(db_session: Session, clean_db: None) -> World:
    return World(db_session)


def _settle_here(session: Session) -> None:
    """``settle`` on the test's own uncommitted rows: the same reads and the
    same delete, in this session."""
    session.flush()
    clearing_open._drop(session, clearing_open._settled_in_sql(session))
    if batch := clearing_open._batch(session, after=None):
        done = clearing_open._settled_by_evidence(session, batch)
        clearing_open._drop(session, {side: batch[side] for side in done})
    session.expire_all()


@pytest.mark.parametrize("name", WRITES)
def test_each_named_write_reopens_the_sides_it_can_change(world: World, name: str) -> None:
    before, write, reopened = WRITES[name]
    session = world.session
    before(world)
    _settle_here(session)
    held = _versions(session)
    # The match makes one merged row no sighting of the transfer's side.
    assert held.keys() == ({(world.transfer.id, world.a.id)} if before is _match else set())
    write(world)
    session.flush()
    now = _versions(session)
    assert {side for side in now if now[side] != held.get(side)} == world.sides(*reopened)


def test_a_write_that_changes_no_evidence_reopens_nothing(world: World) -> None:
    _settle_here(world.session)
    world.sql("UPDATE transactions SET description_enc = NULL WHERE id = :i", i=world.out.id)
    world.sql("UPDATE accounts SET name = 'Renamed' WHERE id = :i", i=world.a.id)
    world.session.add(
        Event(
            type="transaction.updated",
            entity_type="transaction",
            entity_id=world.bank.id,
            payload={"transaction_id": str(world.bank.id)},
        )
    )
    world.session.flush()
    assert _open(world.session) == set()


def test_a_new_row_is_open_until_it_is_settled(world: World) -> None:
    _settle_here(world.session)
    row = world.row([(world.a, -50)], fetch=False, origin="human")
    assert _open(world.session) == {(row.id, world.a.id)}
    _settle_here(world.session)  # no bank row backs it: it stays
    assert _open(world.session) == {(row.id, world.a.id)}
    sides = clearing.balance_sides(world.session, [world.a], clock.ledger_today())
    assert sides.keys() == {(row.id, world.a.id)}


def test_a_side_reopened_while_settle_reads_stays_open(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.session.commit()
    read = clearing_open._settled_by_evidence

    def then_a_write(session: Session, sides: Any) -> set[clearing.SideKey]:
        done = read(session, sides)
        with db.get_sessionmaker()() as other:
            world.session = other
            world.posted_event(world.transfer)
            other.commit()
        return done

    monkeypatch.setattr(clearing_open, "_settled_by_evidence", then_a_write)
    clearing_open.settle()
    with db.get_sessionmaker()() as session:
        assert _open(session) == world.sides("transfer")


def test_settle_skips_a_side_a_writer_holds(world: World) -> None:
    world.session.commit()
    with db.get_sessionmaker()() as writer:
        world.session = writer
        world.posted_event(world.bank)
        writer.flush()
        clearing_open.settle()  # returns: it waits for no one
        with db.get_sessionmaker()() as session:
            assert _open(session) == world.sides("bank")
        writer.rollback()


def test_a_failing_settle_leaves_the_reads_exact(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.session.commit()

    def broken(*args: Any) -> Any:
        raise RuntimeError("synthetic")

    monkeypatch.setattr(clearing_open, "_settled_in_sql", broken)
    assert clearing_open.settle() == 0
    with db.get_sessionmaker()() as session:
        assert _open(session) >= world.sides("bank", "corrected", "transfer", "marked")
        accounts = [world.a, world.b]
        assert clearing.balance_sides(session, accounts, clock.ledger_today()) == {}


def _forgotten(world: World, count: int) -> list[uuid.UUID]:
    """Unbacked rows whose sides are missing from the table, as after a write
    no trigger saw; their ids in key order."""
    rows = [world.row([(world.a, -50 - n)], fetch=False, origin="human") for n in range(count)]
    world.sql("DELETE FROM clearing_open")
    world.session.commit()
    return sorted(row.id for row in rows)


def test_the_recheck_puts_back_a_reversal_that_heads_its_chain(world: World) -> None:
    """Deleting an account could leave one with no replacement (#1635)."""
    reversal = world.row([(world.a, 25)], fetch=False, origin="system", is_reversal=True)
    world.sql("DELETE FROM clearing_open")
    world.session.commit()
    clearing_open.settle(recheck=True)
    with db.get_sessionmaker()() as session:
        assert _open(session) == {(reversal.id, world.a.id)}


def test_a_mark_settles_a_row_only_while_no_other_can_bear_it(world: World) -> None:
    """A row of the same public ID outside the marked row's own line can come
    back to life (a transfer it was linked into, unlinked) and take the mark
    over, and no trigger reopens the marked row for that: its side stays."""
    revision = {"fetch": False, "origin": "human", "stable_id": world.marked.stable_id}
    reversal = world.row([(world.a, 40)], reverses_id=world.marked.id, is_reversal=True, **revision)
    corrected = world.row([(world.a, -40)], reverses_id=reversal.id, **revision)
    _settle_here(world.session)
    assert _open(world.session) == set()  # its own earlier revisions do not count

    linked = world.row([(world.a, 40)], status="void", superseded_by=world.transfer.id, **revision)
    world.posted_event(corrected)
    _settle_here(world.session)
    assert _open(world.session) == {(corrected.id, world.a.id)}

    back = world.row([(world.a, 40)], **revision)
    world.sql("UPDATE transactions SET superseded_by = :b WHERE id = :i", b=back.id, i=linked.id)
    _settle_here(world.session)
    assert _open(world.session) == {(corrected.id, world.a.id), (back.id, world.a.id)}


def _event_on(session: Session, row_id: uuid.UUID) -> None:
    session.add(
        Event(
            type="transaction.posted",
            entity_type="transaction",
            entity_id=row_id,
            payload={"transaction_id": str(row_id)},
        )
    )
    session.flush()


def _recheck_against(writer: Session) -> threading.Thread:
    """The recheck on a thread, once it has finished or has waited for the
    writer past Postgres's deadlock check (1 s): from then on a write that
    waits for the recheck is the one Postgres would end."""
    thread = threading.Thread(target=clearing_open.settle, kwargs={"recheck": True})
    thread.start()
    waiting_since = None
    while thread.is_alive():
        with db.get_sessionmaker()() as session:
            waits = session.scalar(
                text("SELECT count(*) FROM pg_locks WHERE NOT granted AND pid <> pg_backend_pid()")
            )
        waiting_since = (waiting_since or time.monotonic()) if waits else None
        if waiting_since and time.monotonic() - waiting_since > 1.2:
            break
        time.sleep(0.02)
    return thread


def test_the_recheck_never_ends_a_write_it_meets(world: World) -> None:
    """A writer holds the last side and then needs the first."""
    ids = _forgotten(world, 9)
    with db.get_sessionmaker()() as writer:
        _event_on(writer, ids[-1])
        thread = _recheck_against(writer)
        _event_on(writer, ids[0])
        writer.commit()
        thread.join(timeout=20)
    with db.get_sessionmaker()() as session:
        assert {(row_id, world.a.id) for row_id in ids} <= _open(session)


def test_the_recheck_gives_way_to_a_writer_that_holds_the_account(world: World) -> None:
    """The new side's foreign keys wait for the account's lock; the writer
    then needs the side."""
    ids = _forgotten(world, 2)
    with structlog.testing.capture_logs() as logs, db.get_sessionmaker()() as writer:
        writer.execute(select(Account).where(Account.id == world.a.id).with_for_update())
        thread = _recheck_against(writer)
        _event_on(writer, ids[0])
        writer.commit()
        thread.join(timeout=20)
    with db.get_sessionmaker()() as session:
        assert (ids[1], world.a.id) not in _open(session)  # given up, not waited for
    (told,) = [line for line in logs if line["log_level"] == "warning"]
    assert "gave up" in told["event"]
    assert (told["sides"], told["transactions"]) == (2, [str(row_id) for row_id in ids])
    clearing_open.settle(recheck=True)
    with db.get_sessionmaker()() as session:
        assert _open(session) == {(row_id, world.a.id) for row_id in ids}


def test_the_recheck_reports_what_no_trigger_saw(world: World) -> None:
    """Only the sides that are unsettled: the settled ones are read and left
    out, and a second night has nothing to say."""
    ids = _forgotten(world, 2)
    with structlog.testing.capture_logs() as logs:
        clearing_open.settle(recheck=True)
        clearing_open.settle(recheck=True)
    (told,) = [line for line in logs if line["log_level"] == "warning"]
    assert (told["sides"], told["transactions"]) == (2, [str(row_id) for row_id in ids])
    with db.get_sessionmaker()() as session:
        assert _open(session) == {(row_id, world.a.id) for row_id in ids}
