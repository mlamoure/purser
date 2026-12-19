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
The scale case bulk-inserts the import and its corrections. The small case
builds the same kinds of history through the audited ledger service.
"""

import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import cache, partial
from typing import Any

import pytest
from sqlalchemy import func, insert, select, text
from sqlalchemy.orm import Session, selectinload

from purser import (
    audit,
    balances,
    crypto,
    events,
    ledger,
    matching,
    networth,
    sharing,
    transaction_identity,
    transfers,
)
from purser.admin import retired_rows
from purser.core import ledger as core
from purser.db import get_sessionmaker, id_in
from purser.ledger.payees import resolve_payee
from purser.ledger.tx_create import _actor_origin, _tx_audit_shape
from purser.ledger.tx_update import _specs_of
from purser.models import (
    Account,
    ApiToken,
    AuditLog,
    Connection,
    Posting,
    RawFetch,
    Transaction,
    User,
)
from tests.conftest import today


@dataclass(frozen=True)
class _Size:
    rows: int
    corrected: int
    by_rule: int
    converted: int
    merged_pairs: int
    absorbed: int


SCALE = _Size(
    rows=7_000, corrected=4_000, by_rule=400, converted=200, merged_pairs=200, absorbed=200
)
SMALL = _Size(rows=30, corrected=12, by_rule=3, converted=3, merged_pairs=3, absorbed=3)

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


def _base(size: _Size) -> uuid.UUID:
    """The ledger before the import: accounts, categories, a person's token,
    hand-entered rows on every account, a transfer between two of them, and
    the card's bank rows for payments from checking."""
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
        for n in range(size.absorbed):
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


class _BulkWrites:
    """Build the fixture's plain postings before appending their audit and events.

    The ledger's individual writes flush after each row. Here the same
    transaction and posting shapes can be flushed together because the
    fixture already knows which rows are corrected, merged or absorbed.
    """

    def __init__(self, session: Session) -> None:
        self.session = session
        self.rows: list[Transaction] = []
        self.postings: list[dict[str, Any]] = []
        self.voided: list[tuple[Transaction, Transaction]] = []
        self.trail: list[Callable[[], None]] = []

    def record(self, **fields: Any) -> None:
        self.trail.append(partial(audit.record, self.session, entity_type="transaction", **fields))

    def emit(self, **fields: Any) -> None:
        self.trail.append(partial(events.emit, self.session, entity_type="transaction", **fields))

    def post(
        self,
        specs: list[core.PostingSpec],
        *,
        day: date,
        description: str,
        origin: core.Origin,
        actor: uuid.UUID | None = None,
        payee_id: uuid.UUID | None = None,
        content_hash: str | None = None,
        stable_id: uuid.UUID | None = None,
        reverses_id: uuid.UUID | None = None,
        correction: dict[str, str] | None = None,
    ) -> Transaction:
        tx_id = uuid.uuid4()
        tx = Transaction(
            id=tx_id,
            stable_id=stable_id or tx_id,
            date=day,
            status="posted",
            origin=origin.value,
            description=description,
            content_hash=content_hash,
            payee_id=payee_id,
            created_by=actor,
            reverses_id=reverses_id,
            is_reversal=correction is not None and correction["part"] == "reversal",
        )
        self.rows.append(tx)
        self.postings.extend(
            {
                "transaction_id": tx_id,
                "account_id": spec.account_id,
                "amount": spec.amount,
                "currency": spec.currency,
                "memo": spec.memo,
                "takes_difference": spec.takes_difference,
            }
            for spec in specs
        )
        self.record(
            action="transaction.create",
            actor_token_id=actor,
            entity_id=tx_id,
            after=_tx_audit_shape(tx, specs),
        )
        self.emit(
            type_="transaction.posted",
            entity_id=tx_id,
            stable_id=tx.stable_id,
            payload={"date": day.isoformat(), "description": description},
            correction=correction,
        )
        return tx

    def correct(
        self,
        original: Transaction,
        specs: list[core.PostingSpec],
        *,
        actor: uuid.UUID | None,
        origin: core.Origin,
        action: str,
        provenance: dict[str, str] | None = None,
    ) -> Transaction:
        before = _specs_of(original)
        reversal = self.post(
            core.reversal_postings(before),
            day=original.date,
            description=f"Reversal of {original.stable_id}",
            actor=actor,
            origin=core.Origin.SYSTEM,
            stable_id=original.stable_id,
            reverses_id=original.id,
            correction={"part": "reversal", "corrects": str(original.id)},
        )
        assert original.description is not None
        replacement = self.post(
            specs,
            day=original.date,
            description=original.description,
            payee_id=original.payee_id,
            actor=actor,
            origin=origin,
            stable_id=original.stable_id,
            reverses_id=reversal.id,
            correction={"part": "replacement", "corrects": str(original.id)},
        )
        self.record(
            action=action,
            actor_token_id=actor,
            entity_id=original.id,
            before=_tx_audit_shape(original, before),
            after={
                "reversal_id": str(reversal.id),
                "replacement_id": str(replacement.id),
                **_tx_audit_shape(replacement, specs),
                **(provenance or {}),
            },
        )
        return replacement

    def flush(self) -> None:
        # Reversal links point to earlier rows in insertion order. Merge and
        # absorb links point to new rows, so apply those once the targets exist.
        self.session.add_all(self.rows)
        self.session.flush()
        self.session.execute(insert(Posting), self.postings)
        for original, transfer in self.voided:
            original.status = "void"
            original.superseded_by = transfer.id
        self.session.flush()
        balances.mark_dirty(self.session, min(tx.date for tx in self.rows))
        self._append_trail()

    def _append_trail(self) -> None:
        # The audit and event writers each resolve references for a single
        # change. Fixture accounts, actors and transaction identities are
        # fixed now, so reuse those reads across the whole batch.
        resolve_accounts = sharing.account_ids

        @cache
        def account_refs(accounts: tuple[str, ...], requested: tuple[str, ...]) -> list[uuid.UUID]:
            return resolve_accounts(
                self.session, {"accounts": list(accounts), "requested_accounts": list(requested)}
            )

        def account_ids(_session: Session, summary: dict[str, Any]) -> list[uuid.UUID]:
            return list(
                account_refs(
                    tuple(summary.get("accounts") or ()),
                    tuple(summary.get("requested_accounts") or ()),
                )
            )

        stable_ids = dict(self.session.execute(select(Transaction.id, Transaction.stable_id)).all())

        def transaction_refs(
            _session: Session, ids: Collection[uuid.UUID]
        ) -> dict[uuid.UUID, uuid.UUID]:
            return {tx_id: stable_ids[tx_id] for tx_id in ids if tx_id in stable_ids}

        with pytest.MonkeyPatch.context() as patch, self.session.no_autoflush:
            patch.setattr(sharing, "account_ids", account_ids)
            patch.setattr(sharing, "identity", cache(sharing.identity))
            patch.setattr(transaction_identity, "references", transaction_refs)
            for append in self.trail:
                append()


def _import(
    size: _Size, *, bulk: bool
) -> tuple[list[uuid.UUID], list[tuple[uuid.UUID, uuid.UUID]], list[uuid.UUID]]:
    """One commit for the original import rows and checking's card payments."""
    plain: list[uuid.UUID] = []
    pairs: list[tuple[uuid.UUID, uuid.UUID]] = []
    payments: list[uuid.UUID] = []
    with get_sessionmaker()() as session:
        accounts = {p: ledger.account_by_path(session, p) for p in (CHECKING, CARD, SAVINGS)}
        categories = {p: ledger.account_by_path(session, p) for p in CATEGORIES}
        writes = _BulkWrites(session) if bulk else None
        payees: dict[str, uuid.UUID] = {}

        def row(
            path: str, amount: Decimal, n: int, category: str, on: timedelta | None = None
        ) -> uuid.UUID:
            account = accounts[path]
            category_id = categories[category].id
            day = today() - (on or timedelta(days=400 + n // 10))
            payee_name = f"Synthetic Payee {n % 300}"
            description = f"SYNTHETIC EXPORT ROW {n}"
            content_hash = f"qif:scale-{n}"
            if writes is not None:
                if payee_name not in payees:
                    payees[payee_name] = resolve_payee(session, payee_name).id
                return writes.post(
                    core.expand_flat(
                        account_id=account.id,
                        category_id=category_id,
                        amount=amount,
                        currency=account.currency.strip(),
                    ),
                    day=day,
                    payee_id=payees[payee_name],
                    description=description,
                    origin=core.Origin.IMPORT,
                    content_hash=content_hash,
                ).id
            return ledger.create_flat_transaction(
                session,
                account_ref=str(account.id),
                category_ref=str(category_id),
                amount=amount,
                date=day,
                payee_name=payee_name,
                description=description,
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=content_hash,
            ).id

        for n in range(size.merged_pairs):
            amount = Decimal(5000 + n) + Decimal("0.11")
            pairs.append(
                (
                    row(CHECKING, -amount, 2 * n, "expenses.home_s"),
                    row(SAVINGS, amount, 2 * n + 1, "income.pay_s"),
                )
            )
        for n in range(2 * size.merged_pairs, size.rows):
            path = (CHECKING, CARD)[n % 2]
            amount = Decimal(n) + Decimal("0.07")
            plain.append(row(path, -amount, n, CATEGORIES[n % 3]))
        for n in range(size.absorbed):
            payments.append(
                row(
                    CHECKING,
                    -_absorbed_amount(n),
                    size.rows + n,
                    "expenses.home_s",
                    _absorbed_date(n),
                )
            )
        if writes is not None:
            writes.flush()
        session.commit()
    return plain, pairs, payments


def _correction_groups(
    plain: list[uuid.UUID], size: _Size
) -> tuple[list[uuid.UUID], list[uuid.UUID], list[uuid.UUID]]:
    by_person = plain[: size.corrected - size.by_rule]
    by_rule = plain[size.corrected - size.by_rule : size.corrected]
    converted = plain[size.corrected : size.corrected + 2 * size.converted : 2]
    assert len(converted) == size.converted
    return by_person, by_rule, converted


def _correct_with_services(
    token_id: uuid.UUID,
    size: _Size,
    plain: list[uuid.UUID],
    pairs: list[tuple[uuid.UUID, uuid.UUID]],
    payments: list[uuid.UUID],
) -> None:
    by_person, by_rule, converted = _correction_groups(plain, size)
    with get_sessionmaker()() as session:
        token = session.get(ApiToken, token_id)
        assert token is not None
        for tx_id in by_person:
            ledger.update_transaction(
                session, tx_id=tx_id, token=token, category_ref="expenses.fuel_s"
            )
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
        for n, tx_id in enumerate(payments):
            replacement = ledger.update_transaction(
                session, tx_id=tx_id, token=token, category_ref="expenses.fuel_s"
            )
            card_row = session.scalars(
                select(Transaction).where(Transaction.content_hash == f"feed:scale-{n}")
            ).one()
            made = transfers.convert_to_transfer(
                session, tx=card_row, target_ref=CHECKING, token=None, auto_pairing=True
            )
            absorbed_into = ledger.update_transaction(
                session, tx_id=replacement.id, token=token, category_ref=f"[{CARD}]"
            )
            assert absorbed_into.id == made.id
        session.commit()


def _correct_in_bulk(
    token_id: uuid.UUID,
    size: _Size,
    plain: list[uuid.UUID],
    pairs: list[tuple[uuid.UUID, uuid.UUID]],
    payments: list[uuid.UUID],
) -> None:
    by_person, by_rule, converted = _correction_groups(plain, size)
    with get_sessionmaker()() as session:
        token = session.get(ApiToken, token_id)
        assert token is not None
        origin = _actor_origin(token)
        checking = ledger.account_by_path(session, CHECKING)
        reserve = ledger.account_by_path(session, RESERVE)
        food, fuel, home = [ledger.account_by_path(session, path).id for path in CATEGORIES[:3]]
        # Load the original posting shapes together, including the card
        # bank rows that were already in the ledger before this import.
        correction_ids = [*by_person, *by_rule, *converted, *payments]
        correction_ids.extend(tx_id for pair in pairs for tx_id in pair)
        rows = session.scalars(
            select(Transaction)
            .where(
                id_in(Transaction.id, correction_ids)
                | Transaction.content_hash.like("feed:scale-%")
            )
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
        ).all()
        by_id = {tx.id: tx for tx in rows}
        by_hash = {tx.content_hash: tx for tx in rows if tx.content_hash is not None}
        writes = _BulkWrites(session)

        def recategorize(
            tx: Transaction, category: uuid.UUID, *, automated: bool = False
        ) -> Transaction:
            real, _ = ledger._flat_legs(tx)
            specs = core.expand_flat(
                account_id=real.account_id,
                amount=real.amount,
                category_id=category,
                currency=real.currency.strip(),
            )
            return writes.correct(
                tx,
                specs,
                actor=None if automated else token_id,
                origin=core.Origin.RULE if automated else origin,
                action="transaction.categorize" if automated else "transaction.correct",
                provenance={"rule": "synthetic"} if automated else None,
            )

        def convert(tx: Transaction, target: Account, *, automated: bool = False) -> Transaction:
            real, _ = ledger._flat_legs(tx)
            amount = real.amount
            specs = core.expand_transfer(
                from_account_id=real.account_id if amount < 0 else target.id,
                to_account_id=target.id if amount < 0 else real.account_id,
                amount=abs(amount),
                currency=real.currency.strip(),
            )
            transfer = writes.correct(
                tx,
                specs,
                actor=None if automated else token_id,
                origin=core.Origin.SYSTEM if automated else origin,
                action="transfer.convert",
            )
            writes.trail.append(
                partial(
                    transfers._emit_converted,
                    session,
                    transfer=transfer,
                    own_account_id=real.account_id,
                    target=target,
                )
            )
            return transfer

        for tx_id in by_person:
            recategorize(by_id[tx_id], fuel)
        for tx_id in by_rule:
            tx = by_id[tx_id]
            recategorize(
                tx, home if any(p.account_id == food for p in tx.postings) else food, automated=True
            )
        for tx_id in converted:
            convert(by_id[tx_id], reserve)
        for outgoing_id, incoming_id in pairs:
            outgoing, incoming = by_id[outgoing_id], by_id[incoming_id]
            out_leg, _ = ledger._flat_legs(outgoing)
            in_leg, _ = ledger._flat_legs(incoming)
            amount = abs(out_leg.amount)
            transfer = writes.post(
                core.expand_transfer(
                    from_account_id=out_leg.account_id,
                    to_account_id=in_leg.account_id,
                    amount=amount,
                    currency=out_leg.currency.strip(),
                ),
                day=min(outgoing.date, incoming.date),
                description=f"Transfer: {outgoing.description} / {incoming.description}",
                origin=origin,
                actor=token_id,
                stable_id=outgoing.stable_id,
            )
            writes.voided.extend(((outgoing, transfer), (incoming, transfer)))
            sides = {"outgoing_id": str(outgoing_id), "incoming_id": str(incoming_id)}
            pair_key = matching._pair_key(outgoing_id, incoming_id)
            writes.record(
                action="transfer.confirm",
                actor_token_id=token_id,
                entity_id=transfer.id,
                after={**sides, "amount": str(amount)},
            )
            writes.emit(
                type_="transfer.confirmed",
                entity_id=transfer.id,
                dedup_key=pair_key,
                payload={
                    **sides,
                    "outgoing_status": "posted",
                    "incoming_status": "posted",
                    "pair_key": pair_key,
                },
            )
        # A person's correction on checking makes the card's automated
        # path convert in place. The person then absorbs the corrected
        # checking row into that transfer.
        for n, tx_id in enumerate(payments):
            replacement = recategorize(by_id[tx_id], fuel)
            transfer = convert(by_hash[f"feed:scale-{n}"], checking, automated=True)
            writes.voided.append((replacement, transfer))
            writes.record(
                action="transfer.absorb",
                actor_token_id=token_id,
                entity_id=transfer.id,
                after={
                    "absorbed_id": str(replacement.id),
                    "account_id": str(checking.id),
                    "amount": str(core.quantize(-_absorbed_amount(n))),
                    "signal": "user",
                },
            )
            writes.emit(
                type_="transfer.absorbed",
                entity_id=transfer.id,
                payload={
                    "transfer_id": str(transfer.id),
                    "absorbed_id": str(replacement.id),
                    "absorbed_status": "posted",
                    "content_hash": None,
                    "signal": "user",
                },
            )
        writes.flush()
        session.commit()


# The 16,600-row purge took about 230 s in the fast gate (#1514).
# Allow roughly twice that time for runner contention.
@pytest.mark.timeout(480)
def test_purge_seven_thousand_corrected_rows_leaves_no_trace(clean_db: None) -> None:
    token_id = _base(SCALE)
    networth.consume_watermark()
    before = _snapshot()
    _correct_in_bulk(token_id, SCALE, *_import(SCALE, bulk=True))
    _assert_purge(before, SCALE)


def test_purge_corrected_rows_written_through_audited_services(clean_db: None) -> None:
    token_id = _base(SMALL)
    networth.consume_watermark()
    before = _snapshot()
    _correct_with_services(token_id, SMALL, *_import(SMALL, bulk=False))
    with get_sessionmaker()() as session:
        actions = dict(
            session.execute(select(AuditLog.action, func.count()).group_by(AuditLog.action)).all()
        )
    assert actions["transaction.correct"] == SMALL.corrected - SMALL.by_rule + SMALL.absorbed
    assert actions["transaction.categorize"] == SMALL.by_rule
    assert actions["transfer.convert"] == SMALL.converted + SMALL.absorbed
    assert actions["transfer.confirm"] == SMALL.merged_pairs
    assert actions["transfer.absorb"] == SMALL.absorbed
    _assert_purge(before, SMALL)


def _assert_purge(before: dict[str, list[str]], size: _Size) -> None:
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
    corrected = size.corrected + size.converted + size.absorbed
    assert counts["rows_selected"] == size.rows + size.absorbed
    assert counts["corrected_rows"] == corrected
    assert counts["correction_rows"] == 2 * corrected
    assert counts["merged_transfers"] == size.merged_pairs
    # Each absorbing transfer goes with its conversion's reversal, and the
    # card row it was converted from is live again in place.
    assert counts["transfers_reverted"] == size.absorbed
    assert counts["rows_restored"] == size.absorbed
    assert counts["transactions_deleted"] == (
        size.rows + size.absorbed + 2 * corrected + size.merged_pairs + 2 * size.absorbed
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
    if size == SCALE:
        assert summary["transactions_deleted"] > 16_383  # above the old parameter limit (#924)
    assert new_payees > 0 and summary["payees_deleted"] == new_payees
    # A self-hoster's machine, not a benchmark rig: minutes would be wrong.
    assert planned_in < 60, planned_in
    assert applied_in < 120, applied_in

    after = _snapshot()
    assert after.keys() == before.keys()
    differing = [table for table in before if before[table] != after[table]]
    assert differing == [], {t: (len(before[t]), len(after[t])) for t in differing}
