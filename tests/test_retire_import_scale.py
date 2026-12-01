"""Synthetic scale test for retiring an import (issue #846, decision 171).

A 7,000-row import over three accounts, of which 4,000 rows were then
recategorized (3,600 by a person, 400 by a rule), 200 converted to a
transfer in place and 200 pairs merged into transfers, plus 200 checking rows
a person recategorized and then absorbed into transfers a rule had made from
the card's own bank rows (issue #890), is purged with ``--all-accounts
--include-corrections --unlink``: 16,600 rows in one transaction, above the
16,383 where the guarded delete's IN lists passed the driver's parameter
limit (issue #924). The database must then equal, table by
table, the one taken before the import, except for the trail the work left
on purpose (the audit log and the event log): the card's bank rows are back
as they were, and checking holds no leg that stood for a removed row.
Writing the corrections through the audited ledger service takes most of the
run; it lives in its own file so the fast gate runs it only when the purge
changes.
"""

import time
import uuid
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import text

from purser import crypto, ledger, matching, networth, transfers
from purser.admin import retired_rows
from purser.core import ledger as core
from purser.db import get_sessionmaker
from purser.models import ApiToken, Connection, RawFetch, Transaction, User
from tests.conftest import today

ROWS = 7_000
CORRECTED = 4_000
BY_RULE = 400
CONVERTED = 200
MERGED_PAIRS = 200
ABSORBED = 200

CHECKING = "assets.checking_s"
CARD = "liabilities.card_s"
SAVINGS = "assets.savings_s"
RESERVE = "assets.reserve_s"
CATEGORIES = ("expenses.food_s", "expenses.fuel_s", "expenses.home_s", "income.pay_s")

# The trail a purge leaves on purpose: who did what, and what was announced.
TRAIL = {"audit_log", "audit_receipts", "events", "webhook_deliveries", "alembic_version"}
# Bookkeeping stamps of derived state: when a value was last computed, not
# what it is. The values themselves are compared.
STAMPS = {"net_worth_daily": "computed_at", "balance_watermark": "updated_at"}


def _snapshot() -> dict[str, list[str]]:
    with get_sessionmaker()() as session:
        tables = [
            name
            for (name,) in session.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                )
            )
            if name not in TRAIL
        ]
        out: dict[str, list[str]] = {}
        for table in sorted(tables):
            stamp = STAMPS.get(table)
            row = f"(row_to_json(t)::jsonb - '{stamp}')" if stamp else "row_to_json(t)::jsonb"
            out[table] = sorted(
                session.execute(text(f'SELECT ({row})::text FROM "{table}" t')).scalars()
            )
        return out


def _payees() -> int:
    with get_sessionmaker()() as session:
        return int(session.execute(text("SELECT count(*) FROM payees")).scalar_one())


def _absorbed_amount(n: int) -> Decimal:
    return Decimal(9000 + n) + Decimal("0.23")


def _absorbed_date(n: int) -> timedelta:
    return timedelta(days=400 + n // 10)


def _base() -> uuid.UUID:
    """The ledger before the import: accounts, categories, a person's token,
    hand-entered rows on every account, a transfer between two of them, and
    the card's bank rows for 200 payments from checking."""
    with get_sessionmaker()() as session:
        for name, type_, path in (
            ("Checking S", "checking", CHECKING),
            ("Card S", "credit_card", CARD),
            ("Savings S", "savings", SAVINGS),
            ("Reserve S", "savings", RESERVE),
        ):
            ledger.create_account(session, name=name, type_=type_, path=path, actor_token_id=None)
        for path in CATEGORIES:
            ledger.ensure_category_path(session, path, actor_token_id=None)
        user = User(email="retire-scale@example.com")
        session.add(user)
        session.flush()
        token = ApiToken(
            user_id=user.id, name="op", token_hash=uuid.uuid4().hex, scopes=["read", "write"]
        )
        session.add(token)
        session.flush()
        for n in range(30):
            ledger.create_flat_transaction(
                session,
                account_ref=(CHECKING, CARD, SAVINGS)[n % 3],
                category_ref=CATEGORIES[n % 3],
                amount=Decimal(-10 - n),
                date=today() - timedelta(days=n),
                payee_name=f"Kept Payee {n % 5}",
                requested_status=core.Status.POSTED,
                token=token,
            )
        ledger.create_transfer(
            session,
            from_account_ref=CHECKING,
            to_account_ref=SAVINGS,
            amount=Decimal("300.00"),
            date=today() - timedelta(days=3),
            requested_status=core.Status.POSTED,
            token=token,
        )
        connection = Connection(provider="simplefin", status="active")
        session.add(connection)
        session.flush()
        fetch = RawFetch(
            connection_id=connection.id,
            content_hash="scale-fetch",
            payload_enc=crypto.encrypt_json({"accounts": []}),
        )
        session.add(fetch)
        session.flush()
        for n in range(ABSORBED):
            ledger.create_flat_transaction(
                session,
                account_ref=CARD,
                category_ref="income.pay_s",
                amount=_absorbed_amount(n),
                date=today() - _absorbed_date(n),
                payee_name="Card Payment Received",
                description=f"SYNTHETIC CARD PAYMENT {n}",
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                source_fetch_id=fetch.id,
                content_hash=f"feed:scale-{n}",
            )
        session.commit()
        return token.id


def _import() -> tuple[list[uuid.UUID], list[tuple[uuid.UUID, uuid.UUID]], list[uuid.UUID]]:
    """One commit: 7,000 import rows, of which 200 checking/savings pairs,
    and checking's 200 rows for the card payments. Amounts are unique, so no
    conversion finds a counterpart by accident."""
    plain: list[uuid.UUID] = []
    pairs: list[tuple[uuid.UUID, uuid.UUID]] = []
    payments: list[uuid.UUID] = []
    with get_sessionmaker()() as session:
        accounts = {p: ledger.account_by_path(session, p) for p in (CHECKING, CARD, SAVINGS)}
        categories = {p: ledger.account_by_path(session, p) for p in CATEGORIES}

        def row(
            path: str, amount: Decimal, n: int, category: str, on: timedelta | None = None
        ) -> uuid.UUID:
            tx = ledger.create_flat_transaction(
                session,
                account_ref=str(accounts[path].id),
                category_ref=str(categories[category].id),
                amount=amount,
                date=today() - (on or timedelta(days=400 + n // 10)),
                payee_name=f"Synthetic Payee {n % 300}",
                description=f"SYNTHETIC EXPORT ROW {n}",
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=f"qif:scale-{n}",
            )
            return tx.id

        for n in range(MERGED_PAIRS):
            amount = Decimal(5000 + n) + Decimal("0.11")
            pairs.append(
                (
                    row(CHECKING, -amount, 2 * n, "expenses.home_s"),
                    row(SAVINGS, amount, 2 * n + 1, "income.pay_s"),
                )
            )
        for n in range(2 * MERGED_PAIRS, ROWS):
            path = (CHECKING, CARD)[n % 2]
            amount = Decimal(n) + Decimal("0.07")
            plain.append(row(path, -amount, n, CATEGORIES[n % 3]))
        for n in range(ABSORBED):
            payments.append(
                row(CHECKING, -_absorbed_amount(n), ROWS + n, "expenses.home_s", _absorbed_date(n))
            )
        session.commit()
    return plain, pairs, payments


def _correct(
    token_id: uuid.UUID,
    plain: list[uuid.UUID],
    pairs: list[tuple[uuid.UUID, uuid.UUID]],
    payments: list[uuid.UUID],
) -> None:
    """4,000 recategorized (400 of them by a rule), 200 converted in place to
    a transfer to the reserve account, 200 pairs merged. Committed in
    slices, as a person's work would be.

    The card payments: a person recategorized checking's row; a rule then
    made each card bank row a transfer from checking (the machine path never
    merges a row a person categorized, so it converts in place), and the
    person converted the checking row to the card, which absorbed it into
    that transfer."""
    by_person = plain[: CORRECTED - BY_RULE]
    by_rule = plain[CORRECTED - BY_RULE : CORRECTED]
    converted = [tx_id for tx_id in plain[CORRECTED : CORRECTED + 2 * CONVERTED : 2]]
    assert len(converted) == CONVERTED
    for start in range(0, len(by_person), 500):
        with get_sessionmaker()() as session:
            token = session.get(ApiToken, token_id)
            assert token is not None
            for tx_id in by_person[start : start + 500]:
                ledger.update_transaction(
                    session, tx_id=tx_id, token=token, category_ref="expenses.fuel_s"
                )
            session.commit()
    with get_sessionmaker()() as session:
        token = session.get(ApiToken, token_id)
        assert token is not None
        food = ledger.account_by_path(session, "expenses.food_s").id
        home = ledger.account_by_path(session, "expenses.home_s").id
        for tx_id in by_rule:
            tx = session.get(Transaction, tx_id)
            assert tx is not None
            current = {p.account_id for p in tx.postings}
            ledger.recategorize_posted(
                session,
                tx=tx,
                category_id=home if food in current else food,
                token=None,
                provenance={"rule": "synthetic"},
            )
        for tx_id in converted:
            ledger.update_transaction(
                session, tx_id=tx_id, token=token, category_ref=f"[{RESERVE}]"
            )
        for outgoing, incoming in pairs:
            matching.confirm_transfer(
                session, outgoing_id=outgoing, incoming_id=incoming, token=token
            )
        session.commit()
    with get_sessionmaker()() as session:
        token = session.get(ApiToken, token_id)
        assert token is not None
        bank = dict(
            session.execute(
                text(
                    "SELECT content_hash, id FROM transactions "
                    "WHERE content_hash LIKE 'feed:scale-%'"
                )
            ).all()
        )
        for n, tx_id in enumerate(payments):
            replacement = ledger.update_transaction(
                session, tx_id=tx_id, token=token, category_ref="expenses.fuel_s"
            )
            card_row = session.get(Transaction, bank[f"feed:scale-{n}"])
            assert card_row is not None
            made = transfers.convert_to_transfer(
                session, tx=card_row, target_ref=CHECKING, token=None, auto_pairing=True
            )
            absorbed_into = ledger.update_transaction(
                session, tx_id=replacement.id, token=token, category_ref=f"[{CARD}]"
            )
            assert absorbed_into.id == made.id
        session.commit()


def test_purge_seven_thousand_corrected_rows_leaves_no_trace(clean_db: None) -> None:
    token_id = _base()
    networth.consume_watermark()
    before = _snapshot()

    plain, pairs, payments = _import()
    _correct(token_id, plain, pairs, payments)
    new_payees = _payees() - len(before["payees"])
    with get_sessionmaker()() as session:
        batch = session.execute(
            text("SELECT DISTINCT created_at FROM transactions WHERE content_hash LIKE 'qif:%'")
        ).scalar_one()

    with get_sessionmaker()() as session:
        started = time.monotonic()
        plan = retired_rows.plan_purge(session, None, [batch])
        planned_in = time.monotonic() - started
        counts = plan.counts()
    corrected = CORRECTED + CONVERTED + ABSORBED
    assert counts["rows_selected"] == ROWS + ABSORBED
    assert counts["corrected_rows"] == corrected
    assert counts["correction_rows"] == 2 * corrected
    assert counts["merged_transfers"] == MERGED_PAIRS
    # Each absorbing transfer goes with its conversion's reversal, and the
    # card row it was converted from is live again in place.
    assert counts["transfers_reverted"] == ABSORBED
    assert counts["rows_restored"] == ABSORBED
    assert counts["transactions_deleted"] == (
        ROWS + ABSORBED + 2 * corrected + MERGED_PAIRS + 2 * ABSORBED
    )
    assert "--unlink" in (plan.refusal(unlink=False, include_corrections=True) or "")
    assert plan.refusal(unlink=True, include_corrections=True) is None

    with get_sessionmaker()() as session:
        started = time.monotonic()
        summary = retired_rows.execute_purge(
            session,
            None,
            [batch],
            unlink=True,
            include_corrections=True,
            actor_token_id=None,
            previewed=counts,
        )
        session.commit()
        applied_in = time.monotonic() - started
    networth.consume_watermark()
    print(f"plan {planned_in:.1f}s, apply {applied_in:.1f}s, {counts}")
    assert summary["transactions_deleted"] == counts["transactions_deleted"]
    assert summary["transactions_deleted"] > 16_383  # above the old parameter limit (#924)
    assert new_payees > 0 and summary["payees_deleted"] == new_payees
    # A self-hoster's machine, not a benchmark rig: minutes would be wrong.
    assert planned_in < 60, planned_in
    assert applied_in < 120, applied_in

    after = _snapshot()
    assert after.keys() == before.keys()
    differing = [table for table in before if before[table] != after[table]]
    assert differing == [], {t: (len(before[t]), len(after[t])) for t in differing}
