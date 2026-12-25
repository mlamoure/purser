"""Migration 0089 (issue #1042 A9, decision 185): every backed split line of
decisions 118/180 becomes a merge with the same balances and the same
income, the destination's daily history moving to the bank's dates; lines it
cannot convert stay exactly as they were and are reported; the upgrade
never refuses to start; the downgrade refuses while a merge of several
entries exists and otherwise turns each merge back into the older backing.

The older state is built with the ledger's own primitives (a split's
correction pair, a bank row voided into it with lineage, the split's event
recording its backing), as decision 180's code wrote it. Runs against a
scratch database in the session's Postgres container. Synthetic data only.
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
from purser import balances, crypto, events, ledger, splits
from purser import merges as merges_service
from purser.core import ledger as core
from purser.models import Account, Connection, Merge, RawFetch, Suggestion, Transaction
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
    ("postings", "takes_difference", "BOOLEAN NOT NULL DEFAULT false"),
    ("events", "transaction_refs", "JSONB"),
    ("accounts", "credit_limit", "NUMERIC(20, 4)"),
    ("accounts", "feed_cost_basis", "TEXT NOT NULL DEFAULT 'total'"),  # migration 0125
    ("accounts", "investment_kind", "TEXT"),  # migration 0126
    ("accounts", "investment_group", "TEXT"),
    ("accounts", "tax_treatment", "TEXT"),
    ("accounts", "lot_method", "TEXT NOT NULL DEFAULT 'fifo'"),  # migration 0131
    ("accounts", "favorite_at", "TIMESTAMPTZ"),  # migration 0145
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


def _plan_series(session: Session, plan_id: uuid.UUID, middle: date) -> dict[str, Decimal]:
    """The plan's stored running balance (what the balance series and the
    register read) today and on ``middle``."""
    from purser import balances

    return {
        "today": core.quantize(balances.balance_asof(session, plan_id, today())),
        "middle": core.quantize(balances.balance_asof(session, plan_id, middle)),
    }


def _in_transit(session: Session, on: date) -> Decimal:
    total = session.execute(
        sa.text(
            "SELECT COALESCE(SUM(p.amount), 0) FROM postings p "
            "JOIN accounts a ON a.id = p.account_id "
            "JOIN transactions t ON t.id = p.transaction_id "
            "WHERE a.path = 'equity.split_clearing' AND t.status IN ('pending', 'posted') "
            "AND t.date <= :d"
        ),
        {"d": on},
    ).scalar()
    return core.quantize(D(total))


def test_backed_lines_become_merges_with_the_same_balances(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, PREVIOUS)
    _newer_columns(engine, present=True)
    with Session(bind=engine) as session:
        book = Ledger(session)
        # A posted contribution eight days after the paycheck.
        posted = book.row(book.plan, "100.00", 12)
        a = book.backed_split("700.00", 20, [(book.plan, "-100.00", [posted])])
        # A pending backer (one feed sends pending-forever rows per fund).
        fund_a = book.row(book.hsa, "30.00", 18, status="pending")
        fund_b = book.row(book.hsa, "20.00", 18, status="pending")
        book.backed_split("950.00", 19, [(book.hsa, "-50.00", [fund_a, fund_b])])
        # Decision 180's automatic attach: an accepted automatic card.
        auto_row = book.row(book.plan, "60.00", 3)
        auto = book.backed_split("640.00", 6, [(book.plan, "-60.00", [auto_row])])
        session.add(
            Suggestion(
                kind="split_backing",
                fingerprint=f"split_backing:{uuid.uuid4()}",
                source="automatic",
                status="accepted",
                draft={
                    "version": 1,
                    "split_transaction_id": str(auto.id),
                    "split_account": "assets.checking",
                    "split_date": auto.date.isoformat(),
                    "line_target": "[assets.plan]",
                    "line_amount": "-60.00",
                    "account": "assets.plan",
                    "rows": [
                        {
                            "id": str(auto_row.id),
                            "date": auto_row.date.isoformat(),
                            "amount": "60.00",
                            "status": "posted",
                        }
                    ],
                    "automatic": True,
                    "taken_back": False,
                },
                subject_account_id=book.plan.id,
            )
        )
        # A rejected card (decision 180's memory) stays rejected.
        session.add(
            Suggestion(
                kind="split_backing",
                fingerprint=f"split_backing:{uuid.uuid4()}",
                source="detected",
                status="rejected",
                draft={"version": 1},
                subject_account_id=book.plan.id,
            )
        )
        # A line on an account closed since: never converted, left exact.
        old = book.row(book.closed, "25.00", 30)
        closed_split = book.backed_split("475.00", 32, [(book.closed, "-25.00", [old])])
        book.closed.closed_at = book.closed.created_at
        session.flush()
        from purser import balances

        balances.recompute_running(session)  # a raw session has no commit hook
        session.commit()
        before = _balances(session)
        middle = today() - timedelta(days=15)  # between a's split and its row
        before_middle = _balances(session, middle)
        ids = {"a": a.id, "closed": closed_split.id}
        income_before = before["income.salary"]
        series_before = _plan_series(session, book.plan.id, middle)
    _newer_columns(engine, present=False)

    # The preflight, with the new code on the database not yet upgraded:
    # every migration and the conversion inside one transaction, rolled back.
    from purser import cli, merges

    with Session(bind=engine) as session:
        try:
            report = merges.preflight(session, upgrade=cli.upgrade_in_transaction)
        finally:
            session.rollback()
    assert report["upgraded"] is False
    # Only the closed account's line is kept as it is (decision 221).
    assert report["converted"] == 3
    assert [r["reason"] for r in report["kept"]] == ["closed_account"]
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == PREVIOUS

    # The migration adds schema only; the first start converts.
    command.upgrade(cfg, "head")
    with Session(bind=engine) as session:
        assert len(merges.legacy_backed(session)) == 4
        assert session.execute(sa.select(sa.func.count()).select_from(Merge)).scalar() == 0
    converted = merges.convert_pending()
    assert converted is not None and converted.converted == 3
    assert [r["reason"] for r in converted.kept] == ["closed_account"]
    # Idempotent: the next start finds no line left in the old shape.
    again = merges.convert_pending()
    assert again is not None and (again.lines, again.converted, again.kept) == (0, 0, [])

    with Session(bind=engine) as session:
        # The stored running balances were recomputed with the conversion
        # (the rehearsal's finding: they stayed on the split's dates).
        assert (
            session.execute(sa.text("SELECT running_dirty_from FROM balance_watermark")).scalar()
            is None
        )
        plan_id = session.execute(
            sa.text("SELECT id FROM accounts WHERE path = 'assets.plan'")
        ).scalar_one()
        series_after = _plan_series(session, plan_id, middle)
        assert series_after["today"] == series_before["today"]
        assert series_after["middle"] == series_before["middle"] - D("100.00")
        # Converted quietly: no merge.created burst to admin webhooks.
        assert (
            session.execute(
                sa.text(
                    "SELECT COUNT(*) FROM events WHERE type IN "
                    "('merge.created', 'transaction.split_backing_added', "
                    "'transaction.split_backing_removed')"
                )
            ).scalar()
            == 0
        )
        after = _balances(session)
        # Every balance and every income total identical today.
        assert after == before
        assert after["income.salary"] == income_before
        # The destination's history moved to the bank's date only.
        after_middle = _balances(session, middle)
        assert after_middle["assets.plan"] == before_middle["assets.plan"] - D("100.00")
        assert after_middle["assets.checking"] == before_middle["assets.checking"]
        assert _in_transit(session, middle) == D("100.00")  # net worth never dips
        assert _in_transit(session, today()) == D("0.00")
        merges = session.execute(sa.select(Merge).where(Merge.unmerged_at.is_(None))).scalars()
        made = sorted(
            (m.kind, m.converted, m.automatic, len(m.entries), len(m.rows)) for m in merges
        )
        assert made == [
            ("feed_rows", True, False, 1, 1),
            ("feed_rows", True, False, 1, 2),
            ("feed_rows", True, True, 1, 1),
            ("kept", False, False, 1, 0),
        ]
        # The pending backers are live pendings again, now the record.
        pendings = session.execute(
            sa.text(
                "SELECT COUNT(*) FROM transactions t JOIN postings p ON p.transaction_id = t.id "
                "JOIN accounts a ON a.id = p.account_id "
                "WHERE t.status = 'pending' AND a.path = 'equity.split_clearing'"
            )
        ).scalar()
        assert pendings == 2
        # The closed account's line keeps its folded row and is Kept.
        closed_head = session.get(Transaction, ids["closed"])
        assert closed_head is not None and splits.current_backers(session, closed_head)
        (kept,) = merges_service.split_entries(session, closed_head)
        assert kept.kept and kept.settled
        cards = {c.status: c for c in session.execute(sa.select(Suggestion)).scalars()}
        assert cards["rejected"].status == "rejected"
        assert "merge_id" in cards["accepted"].draft
        # The retired setting's row is gone.
        assert (
            session.execute(
                sa.text("SELECT COUNT(*) FROM app_settings WHERE key = 'split_backing_auto_attach'")
            ).scalar()
            == 0
        )

    # The downgrade refuses while a merge of bank rows stands (decision 221:
    # the old shape's writer is gone), and changes nothing.
    with pytest.raises(RuntimeError, match=r"merge\(s\) settle split entries"):
        command.downgrade(cfg, PREVIOUS)
    with Session(bind=engine) as session:
        assert _balances(session) == before


def test_the_downgrade_refuses_while_a_merge_stands(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    from purser import merges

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


def test_0103_removes_the_retired_event_from_stored_webhooks(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    """Decision 221: ``transaction.split_backing_posted`` is retired, and 0103
    removes it from stored subscriptions as 0102 did for its own retired
    event: one that named it and another event keeps the other and can be
    edited again (an OpenClaw subscription is checked against the registry
    on every edit); one that named only it is left with none."""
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
            openclaw={"token": "hook-token-0103"},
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
    command.downgrade(cfg, "0102")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE webhook_subscriptions SET event_types = CASE WHEN id = :o "
                "THEN ARRAY['transaction.split_backing_posted', 'merge.created'] "
                "ELSE ARRAY['transaction.split_backing_posted'] END"
            ),
            {"o": ids["openclaw"]},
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
