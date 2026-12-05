"""Review of PR #1049: the automatic one-to-one match pairs a group of
interchangeable entries with exact rows even when there are MORE exact rows
than entries (an employer match of the same figure), although one entry
alone with two exact rows is a card ("two would be a guess")."""

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import split_backing
from purser.models import Merge
from tests.test_migration_merges import Ledger

D = Decimal


def test_surplus_exact_rows_are_a_card_not_automatic(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    # Two weekly paychecks, each with a [Plan] -100.00 line, still waiting.
    book.backed_split("700.00", 12, [(book.plan, "-100.00", [])])
    book.backed_split("700.00", 5, [(book.plan, "-100.00", [])])
    # The plan's feed: the first deferral, an employer match of the same
    # figure on the same day, and the second deferral.
    book.row(book.plan, "100.00", 4)
    book.row(book.plan, "100.00", 4)
    book.row(book.plan, "100.00", 1)
    db_session.flush()
    settled = split_backing.settle_arrivals(db_session)
    made = db_session.execute(select(Merge)).scalars().all()
    print("settled", settled, "merges", len(made))
    # Three exact rows for two interchangeable entries: which two is a guess.
    assert settled == 0


def test_one_entry_two_rows_is_a_card(clean_db: None, db_session: Session) -> None:
    book = Ledger(db_session)
    book.backed_split("700.00", 12, [(book.plan, "-100.00", [])])
    book.row(book.plan, "100.00", 4)
    book.row(book.plan, "100.00", 4)
    db_session.flush()
    assert split_backing.settle_arrivals(db_session) == 0
