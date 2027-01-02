"""Migration 0089 (issue #1042 A9, decision 185): the schema of merges. A
split line of decisions 118/180 (its bank rows voided into the split) stays
as it is, settled; the downgrade refuses while a merge stands. And the
migrations that take a retired event out of stored webhooks (0103, 0154).

The older state is built with the ledger's own primitives (a split's
correction pair, a bank row voided into it with lineage, the split's event
recording its backing), as decision 180's code wrote it: ``Ledger``, which
other test files use too. Runs against a scratch database in the session's
Postgres container. Synthetic data only.
"""

import os
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import Session

import purser.config
import purser.db
from purser import balances, crypto, events, ledger, merges, splits
from purser.core import ledger as core
from purser.models import Account, Connection, Merge, RawFetch, Transaction
from tests.conftest import TEST_ENCRYPTION_KEY, today

D = Decimal
PREVIOUS = "0088"
# Columns today's model has, on the tables the old-model ledger below writes,
# that the schema at PREVIOUS lacks. The ORM names every column of a table in
# its INSERT, so each is added for the build and dropped before any migration
# runs; its own migration then adds it as it does on a real database.
NEWER_COLUMNS = (
    ("transactions", "remind_on", "DATE"),  # migration 0106
    ("transactions", "stable_id", "UUID"),
    ("transactions", "is_reversal", "BOOLEAN DEFAULT false"),
    ("transactions", "reopened_from_id", "UUID"),
    ("transactions", "split_line_date", "DATE"),
    ("transactions", "entry_terms_enc", "BYTEA"),
    ("transactions", "change_note_enc", "BYTEA"),  # migration 0160
    ("postings", "takes_difference", "BOOLEAN NOT NULL DEFAULT false"),
    ("events", "transaction_refs", "JSONB"),
    ("payees", "display_name_enc", "BYTEA"),  # migration 0159
    ("payees", "display_name_bidx", "TEXT"),
    ("accounts", "credit_limit", "NUMERIC(20, 4)"),
    ("accounts", "feed_cost_basis", "TEXT NOT NULL DEFAULT 'total'"),  # migration 0125
    ("accounts", "investment_kind", "TEXT"),  # migration 0126
    ("accounts", "investment_group", "TEXT"),
    ("accounts", "tax_treatment", "TEXT"),
    ("accounts", "lot_method", "TEXT NOT NULL DEFAULT 'fifo'"),  # migration 0131
    ("accounts", "favorite_at", "TIMESTAMPTZ"),  # migration 0145
    ("accounts", "transfer_alert_days", "SMALLINT"),  # migration 0164
    ("accounts", "bank_link_evidence_enc", "BYTEA"),  # migration 0165
    ("raw_fetches", "bank_link_check", "BOOLEAN NOT NULL DEFAULT false"),  # migration 0165
)


def _newer_columns(engine: sa.Engine, *, present: bool) -> None:
    with engine.begin() as conn:
        for table, column, type_ in NEWER_COLUMNS:
            action = f"ADD COLUMN {column} {type_}" if present else f"DROP COLUMN {column}"
            conn.execute(sa.text(f"ALTER TABLE {table} {action}"))


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_merges WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_merges"))
    admin.dispose()
    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_merges"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    # The app's own engine (its key store reads through it) on the scratch
    # database for the test, and back afterwards.
    old = os.environ.get("PURSER_DATABASE_URL")

    def reset() -> None:
        purser.config.get_settings.cache_clear()
        purser.db.get_engine.cache_clear()
        purser.db.get_sessionmaker.cache_clear()
        crypto.reset_dek_cache()

    os.environ["PURSER_DATABASE_URL"] = scratch_url
    reset()
    try:
        yield cfg, engine
    finally:
        purser.db.get_engine().dispose()
        engine.dispose()
        if old is None:
            os.environ.pop("PURSER_DATABASE_URL", None)
        else:
            os.environ["PURSER_DATABASE_URL"] = old
        reset()


class Ledger:
    """The older model's backed splits, built in one session."""

    def __init__(self, session: Session) -> None:
        self.session = session
        connection = Connection(provider="simplefin", status="active")
        session.add(connection)
        session.flush()
        self.connection = connection
        self.checking = self._account("Checking", "checking", "assets.checking")
        self.plan = self._account("Plan", "savings", "assets.plan")
        self.hsa = self._account("HSA", "savings", "assets.hsa")
        self.closed = self._account("Old plan", "savings", "assets.old_plan")
        self.salary = ledger.ensure_category_path(session, "income.salary", actor_token_id=None)
        self.misc = ledger.ensure_category_path(
            session, "income.uncategorized", actor_token_id=None
        )

    def _account(self, name: str, type_: str, path: str) -> Account:
        return ledger.create_account(
            self.session,
            name=name,
            type_=type_,
            path=path,
            connection_id=self.connection.id,
            external_id=f"EXT-{path}",
            actor_token_id=None,
        )

    def row(
        self,
        account: Account,
        amount: str,
        days_ago: int,
        status: str = "posted",
        *,
        source_fetch_id: uuid.UUID | None = None,
    ) -> Transaction:
        return ledger.create_flat_transaction(
            self.session,
            account_ref=str(account.id),
            category_ref=str(self.misc.id if D(amount) > 0 else self.salary.id),
            amount=D(amount),
            date=today() - timedelta(days=days_ago),
            payee_name="EXAMPLE PAYROLL" if account is self.checking else "PLAN",
            requested_status=core.Status(status),
            origin=core.Origin.IMPORT,
            token=None,
            source_fetch_id=source_fetch_id,
            content_hash=uuid.uuid4().hex,
        )

    def backed_split(
        self, pay: str, days_ago: int, lines: list[tuple[Account, str, list[Transaction]]]
    ) -> Transaction:
        """A paycheck split with [Account] lines, each backed by ``rows`` the
        old way: voided into the split with lineage, recorded on its event."""
        fetch = RawFetch(
            connection_id=self.connection.id,
            content_hash=uuid.uuid4().hex,
            payload_enc=crypto.encrypt_json({"accounts": []}),
        )
        self.session.add(fetch)
        self.session.flush()
        paycheck = self.row(self.checking, pay, days_ago, source_fetch_id=fetch.id)
        lines_total = sum((D(amount) for _, amount, _ in lines), D(0))
        specs = core.expand_split(
            account_id=self.checking.id,
            amount=D(pay),
            lines=[
                core.SplitLine(self.salary.id, D(pay) - lines_total, None, False),
                *(core.SplitLine(acct.id, D(amount), None, True) for acct, amount, _ in lines),
            ],
            currency="USD",
        )
        head = ledger.reverse_and_replace_with_specs(
            self.session,
            tx=paycheck,
            token=None,
            replacement_specs=specs,
            origin=core.Origin.HUMAN,
            action="transaction.split",
            split_account_id=self.checking.id,
        )
        recorded = [{"target": "income.salary", "amount": str(D(pay) - lines_total), "backing": []}]
        for acct, amount, rows in lines:
            recorded.append(
                {
                    "target": f"[{acct.path}]",
                    "amount": amount,
                    "backing": [{"id": str(r.id), "status": r.status} for r in rows],
                }
            )
            for r in rows:
                # Decision 118's fold: void, with lineage to the split.
                r.status = "void"
                r.superseded_by = head.id
                self.session.flush()
                balances.mark_dirty(self.session, r.date)
        events.emit(
            self.session,
            type_=splits.EVENT_SPLIT,
            entity_type="transaction",
            entity_id=head.id,
            payload={
                "seq": 1,
                "transaction_id": str(head.id),
                "replaces_id": str(paycheck.id),
                "account": "assets.checking",
                "amount": pay,
                "lines": recorded,
                "restored_ids": [],
            },
        )
        self.session.flush()
        return head


def _balances(session: Session, on: date | None = None) -> dict[str, Decimal]:
    rows = session.execute(
        sa.text(
            "SELECT a.path::text, COALESCE(SUM(p.amount) FILTER (WHERE t.id IS NOT NULL), 0) "
            "FROM accounts a "
            "LEFT JOIN postings p ON p.account_id = a.id "
            "LEFT JOIN transactions t ON t.id = p.transaction_id "
            "AND t.status IN ('pending', 'posted') AND (:d IS NULL OR t.date <= :d) "
            "WHERE a.path::text NOT LIKE 'equity%' "
            "GROUP BY a.path ORDER BY a.path"
        ).bindparams(sa.bindparam("d", type_=sa.Date)),
        {"d": on},
    ).all()
    return {path: core.quantize(D(total)) for path, total in rows}


def test_backed_lines_stay_settled_through_the_upgrade(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    """A database that never started a release that converted them: its backed
    lines reach the current schema in the old shape, settled, with every
    balance as it was and no merge."""
    cfg, engine = scratch_db
    command.upgrade(cfg, PREVIOUS)
    _newer_columns(engine, present=True)
    with Session(bind=engine) as session:
        book = Ledger(session)
        posted = book.row(book.plan, "100.00", 12)
        # Pending backers (one feed sends pending-forever rows per fund).
        fund_a = book.row(book.hsa, "30.00", 18, status="pending")
        fund_b = book.row(book.hsa, "20.00", 18, status="pending")
        heads = [
            book.backed_split("700.00", 20, [(book.plan, "-100.00", [posted])]).id,
            book.backed_split("950.00", 19, [(book.hsa, "-50.00", [fund_a, fund_b])]).id,
        ]
        session.execute(
            sa.text(
                "INSERT INTO app_settings (key, value)"
                " VALUES ('split_backing_auto_attach', CAST('true' AS jsonb))"
            )
        )
        session.commit()
        before = _balances(session)
    _newer_columns(engine, present=False)
    command.upgrade(cfg, "head")
    with Session(bind=engine) as session:
        assert _balances(session) == before
        assert session.execute(sa.select(sa.func.count()).select_from(Merge)).scalar() == 0
        for head_id, rows in zip(heads, (1, 2), strict=True):
            head = session.get(Transaction, head_id)
            assert head is not None and len(splits.current_backers(session, head)) == rows
            (entry,) = merges.split_entries(session, head)
            assert entry.legacy and entry.settled and not entry.kept
        # The retired setting's row is gone.
        assert (
            session.execute(
                sa.text("SELECT COUNT(*) FROM app_settings WHERE key = 'split_backing_auto_attach'")
            ).scalar()
            == 0
        )


def test_the_downgrade_refuses_while_a_merge_stands(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "head")
    with Session(bind=engine) as session:
        book = Ledger(session)
        heads = []
        for pay, line in (("700.00", "-100.00"), ("1400.00", "-200.00")):
            paycheck = book.row(book.checking, pay, 10)
            specs = core.expand_split(
                account_id=book.checking.id,
                amount=D(pay),
                lines=[
                    core.SplitLine(book.salary.id, D(pay) - D(line), None, False),
                    core.SplitLine(book.plan.id, D(line), None, True),
                ],
                currency="USD",
            )
            heads.append(
                ledger.reverse_and_replace_with_specs(
                    session,
                    tx=paycheck,
                    token=None,
                    replacement_specs=specs,
                    origin=core.Origin.HUMAN,
                    split_account_id=book.checking.id,
                )
            )
        row = book.row(book.plan, "300.00", 1)
        made: dict[str, Any] = merges.merge(
            session,
            entries=[merges.EntryRef(h.id) for h in heads],
            row_ids=[row.id],
            token=None,
        )
        session.commit()
        before = _balances(session)
    with pytest.raises(RuntimeError, match=r"merge\(s\) settle split entries"):
        command.downgrade(cfg, PREVIOUS)
    with Session(bind=engine) as session:
        merges.unmerge(session, merge_id=uuid.UUID(made["merge_id"]), token=None)
        session.commit()
    command.downgrade(cfg, PREVIOUS)
    with Session(bind=engine) as session:
        # Unmerged: the two entries and the row all count, as the older
        # model's unbacked lines beside their row.
        assert _balances(session)["assets.plan"] == before["assets.plan"] + D("300.00")


@pytest.mark.parametrize(
    ("revision", "event"),
    [
        ("0103", "transaction.split_backing_posted"),
        ("0154", "transaction.split_backing_added"),
    ],
)
def test_a_retired_event_leaves_stored_webhooks(
    scratch_db: tuple[Config, sa.Engine], revision: str, event: str
) -> None:
    """``transaction.split_backing_posted`` (decision 221) and
    ``transaction.split_backing_added`` (#1597) are retired: their migrations
    remove them from stored subscriptions. One that named it and another
    event keeps the other and can be edited again (an OpenClaw subscription
    is checked against the registry on every edit); one that named only it is
    left with none."""
    from purser import webhooks

    cfg, engine = scratch_db
    command.upgrade(cfg, "head")
    with Session(bind=engine) as session:
        openclaw = webhooks.create_subscription(
            session,
            url="https://gateway.example.net",
            event_types=["merge.created"],
            secret=None,
            actor_token_id=None,
            kind="openclaw",
            openclaw={"token": "hook-token-0000"},
        )
        only = webhooks.create_subscription(
            session,
            url="https://hooks.example.com/only",
            event_types=["merge.created"],
            secret=None,
            actor_token_id=None,
        )
        session.commit()
        ids = {"openclaw": openclaw.id, "only": only.id}
    command.downgrade(cfg, f"{int(revision) - 1:04d}")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE webhook_subscriptions SET event_types = CASE WHEN id = :o "
                "THEN ARRAY[:e, 'merge.created'] ELSE ARRAY[:e] END"
            ),
            {"o": ids["openclaw"], "e": event},
        )
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        stored = dict(
            conn.execute(sa.text("SELECT id, event_types FROM webhook_subscriptions")).all()
        )
    assert stored == {ids["openclaw"]: ["merge.created"], ids["only"]: []}
    with Session(bind=engine) as session:
        edited = webhooks.update_subscription(
            session,
            subscription_id=ids["openclaw"],
            changes={"active": False},
            actor_token_id=None,
        )
        assert edited.active is False
        session.commit()
