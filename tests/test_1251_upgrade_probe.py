"""A clean 0110 installation with a synthetic year of open dues upgrades once."""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, func, insert, select, text
from sqlalchemy.orm import Session

from purser import balances, clearing, expected, ledger, schedules
from purser.models import Account, ApiToken, Connection, Event, Schedule, Transaction
from tests.conftest import PinnedClock, today


def test_forward_upgrade_books_one_year_of_open_dues(
    migrated_engine: Engine, pinned_clock: PinnedClock
) -> None:
    with migrated_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
        admin.exec_driver_sql("CREATE DATABASE purser_1251_upgrade")
    engine = create_engine(migrated_engine.url.set(database="purser_1251_upgrade"))
    root = Path(__file__).resolve().parent.parent
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0110")

    end = today()
    original_clock = pinned_clock.instant
    pinned_clock.advance(timedelta(days=-365))
    with Session(engine) as session:
        feed = Connection(provider="simplefin")
        session.add(feed)
        session.flush()
        # Seed only columns that existed in revision 0110.
        account_rows = insert(Account.__table__).returning(Account.id)
        category_path = "expenses.example_bills"
        category_id = session.scalar(
            account_rows.values(
                path=category_path,
                name="Example bills",
                type="category_expense",
                is_virtual=True,
            )
        )
        ids = [
            session.scalar(
                account_rows.values(
                    path=f"assets.example_{index}",
                    name=f"Example account {index}",
                    type="checking",
                    external_id=f"bank-{index}",
                    connection_id=feed.id,
                    feed_start=today(),
                )
            )
            for index in range(2)
        ]

        def open_row(account_id, amount, date, origin, schedule_id=None):
            row_id = session.execute(
                text("""
                    INSERT INTO transactions (date, status, origin, schedule_id, occurrence_date)
                    VALUES (:day, 'expected', :origin, :schedule_id, :occurrence_date)
                    RETURNING id
                """),
                {
                    "day": date,
                    "origin": origin,
                    "schedule_id": schedule_id,
                    "occurrence_date": date if schedule_id else None,
                },
            ).scalar_one()
            session.execute(
                text("""
                    INSERT INTO postings (transaction_id, account_id, amount, currency)
                    VALUES (:row_id, :account_id, :amount, 'USD'),
                           (:row_id, :category_id, :opposite, 'USD')
                """),
                {
                    "row_id": row_id,
                    "account_id": account_id,
                    "category_id": category_id,
                    "amount": Decimal(amount),
                    "opposite": -Decimal(amount),
                },
            )
            return row_id

        for index, (account_id, amount) in enumerate(
            [(ids[0], "-86.40"), (ids[0], "-39.25"), (ids[1], "-61.75")],
            1,
        ):
            first = end - timedelta(days=360)
            schedule_id = session.scalar(
                insert(Schedule.__table__)
                .values(
                    name_enc=f"Example bill {index}",
                    account_id=account_id,
                    category_path=category_path,
                    rrule="FREQ=DAILY;INTERVAL=30",
                    dtstart=first,
                    amount_type="fixed",
                    amount=Decimal(amount),
                    source="manual",
                )
                .returning(Schedule.id)
            )
            for slot in range(13):
                open_row(account_id, amount, first + timedelta(days=30 * slot), "rule", schedule_id)
        hand = [
            open_row(ids[0], amount, end + timedelta(days=days), "human")
            for amount, days in [("-38.40", -3), ("-18.20", -40), ("-28.15", 3)]
        ]
        assert not ledger.account_balances(session, ids)
        before_events = session.scalar(select(func.count(Event.id)))
        session.commit()
    pinned_clock.set(original_clock)

    # Run the schedule migration from the schema already shipped on main.
    for revision in ("0115", "head"):
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, revision)
    with Session(engine) as session:
        assert session.scalar(select(func.count(Event.id))) == before_events
        assert (
            session.scalar(select(Transaction.status).where(Transaction.id == hand[2]))
            == "expected"
        )
        assert ledger.account_balances(session, ids) == {
            ids[0]: Decimal("-1690.05"),
            ids[1]: Decimal("-802.75"),
        }
        assert balances.balance_asof(session, ids[0], end) == Decimal("-1690.05")
        assert (
            session.scalar(
                text("""
            SELECT count(*) FROM transactions WHERE schedule_id IS NOT NULL AND status = 'pending'
            """)
            )
            == 39
        )
        accounts = list(session.scalars(select(Account).where(Account.id.in_(ids))))
        marks = clearing.balance_sides(session, accounts, end)
        assert len(marks) == 41
        assert all((item, ids[0]) in marks for item in hand[:2])
        token = ApiToken(kind="session", scopes=["write"])
        entry = session.scalars(
            select(Transaction).where(Transaction.schedule_id.is_not(None)).limit(1)
        ).one()
        assert entry.entry_terms is not None
        with pytest.raises(expected.AlreadySettled):
            expected.skip(session, tx_id=entry.id, token=token)
        with pytest.raises(ledger.LedgerError, match="not a live schedule instance"):
            schedules.reset_instance(session, tx_id=entry.id, token=token)
    engine.dispose()
