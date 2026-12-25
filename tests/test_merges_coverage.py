"""Coverage on an account with no starting balance and no ``feed_start``
(review of PR #1049, SHOULD 4): it starts at the feed's own reach, so a
back-dated split entry the feed will never send does not wait forever, and
the true-up does not hold it."""

import uuid
from datetime import timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from purser import crypto, ledger, merges
from purser.core import ledger as core
from purser.feed import service as feed_service
from purser.models import Account, RawFetch, Transaction
from tests.conftest import today
from tests.test_migration_merges import Ledger

D = Decimal


def _entry(book: Ledger, days_ago: int) -> Transaction:
    head = book.backed_split("700.00", days_ago, [(book.plan, "-100.00", [])])
    book.session.flush()
    return head


def _state(session: Session, account: Account, head: Transaction) -> str:
    (entry,) = merges.split_entries(session, head)
    return merges.entry_state(entry, merges.coverage(session, account))


def test_before_any_fetch_coverage_is_the_connection_days_first_window(
    clean_db: None, db_session: Session
) -> None:
    book = Ledger(db_session)
    reach = book.connection.created_at.date() - timedelta(days=feed_service.FIRST_SYNC_DAYS)
    assert merges.coverage(db_session, book.plan).start == reach
    old = _entry(book, (today() - reach).days + 30)  # before anything the feed reaches
    recent = _entry(book, 5)
    assert _state(db_session, book.plan, old) == "before_feed"
    assert _state(db_session, book.plan, recent) == "waiting"
    held, count = merges.held_for_waiting(db_session, book.plan, today())
    assert (held, count) == (D("100.00"), 1)  # the recent one only


def test_coverage_reaches_back_to_the_earliest_feed_row(
    clean_db: None, db_session: Session
) -> None:
    book = Ledger(db_session)
    fetch = RawFetch(
        connection_id=book.connection.id,
        content_hash=uuid.uuid4().hex,
        payload_enc=crypto.encrypt_json({"accounts": []}),
    )
    db_session.add(fetch)
    db_session.flush()
    first_window = fetch.fetched_at.date() - timedelta(days=feed_service.FIRST_SYNC_DAYS)
    assert merges.coverage(db_session, book.plan).start == first_window
    # A backfill brought a row from further back: coverage follows it.
    far = (today() - first_window).days + 40
    ledger.create_flat_transaction(
        db_session,
        account_ref=str(book.plan.id),
        category_ref=str(book.misc.id),
        amount=D("10.00"),
        date=today() - timedelta(days=far),
        requested_status=core.Status.POSTED,
        origin=core.Origin.IMPORT,
        token=None,
        content_hash=uuid.uuid4().hex,
        source_fetch_id=fetch.id,
    )
    db_session.flush()
    assert merges.coverage(db_session, book.plan).start == today() - timedelta(days=far)


def test_an_account_without_a_feed_has_no_reach(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    manual = ledger.create_account(
        db_session,
        name="Manual",
        type_="savings",
        path="assets.manual",
        actor_token_id=None,
    )
    assert merges.feed_reach(db_session, manual) is None
    assert merges.coverage(db_session, manual).start is None
    assert book  # the ledger's accounts exist beside it


def test_many_accounts_are_read_as_each_one_is(clean_db: None, db_session: Session) -> None:
    """``coverages`` in one read gives what ``coverage`` gives account by
    account."""
    book = Ledger(db_session)
    manual = ledger.create_account(
        db_session, name="Manual", type_="savings", path="assets.manual", actor_token_id=None
    )
    started = ledger.create_account(
        db_session, name="Started", type_="savings", path="assets.started", actor_token_id=None
    )
    started.feed_start = today() - timedelta(days=9)
    db_session.flush()
    accounts = [book.plan, manual, started]
    many = merges.coverages(db_session, accounts)
    assert many == {a.id: merges.coverage(db_session, a) for a in accounts}
    assert many[manual.id].start is None
    assert many[started.id].start == today() - timedelta(days=9)
    assert many[book.plan.id].start == merges.feed_reach(db_session, book.plan)
    assert merges.coverages(db_session, []) == {}
