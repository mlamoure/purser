"""Retiring an import with everything derived from it, withdrawing a
reconciliation and removing hand-entered rows (issues #846, #847, decision
171).

The situation: a person imported history from a text export, corrected
much of it (recategorized rows, converted payments to transfers, merged
transfers, split rows, reconciled), entered a few rows by hand, and now
has a better source to import instead. These tests drive each removal
through the service and the CLI. Batches are told apart by their commit,
so every helper commits (``clean_db`` wipes the ledger between tests).

All data is synthetic.
"""

import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from purser import (
    balances,
    crypto,
    ledger,
    qif_import,
    reconciliation,
    splits,
    starting_balance,
)
from purser.admin import reconciliation_withdraw, retired_rows
from purser.admin.feed_repair import RepairRefused
from purser.core import ledger as core
from purser.db import get_sessionmaker
from purser.feed import drift
from purser.models import (
    Account,
    AccountReconciliation,
    AccountStartingBalance,
    ApiToken,
    AuditLog,
    Connection,
    Event,
    Posting,
    RawFetch,
    Transaction,
    User,
)
from tests.conftest import reset_db, today

CHECKING = "assets.checking_r"
CARD = "liabilities.card_r"
SAVINGS = "assets.savings_r"
FOOD = "expenses.food_r"
FUEL = "expenses.fuel_r"
PAY = "income.pay_r"


# --------------------------------------------------------------------------
# World builders: each helper commits (one call = one creation batch)
# --------------------------------------------------------------------------


def _world() -> uuid.UUID:
    """Three accounts, three categories and a person's token."""
    with get_sessionmaker()() as session:
        ledger.create_account(
            session, name="Checking R", type_="checking", path=CHECKING, actor_token_id=None
        )
        ledger.create_account(
            session, name="Card R", type_="credit_card", path=CARD, actor_token_id=None
        )
        ledger.create_account(
            session, name="Savings R", type_="savings", path=SAVINGS, actor_token_id=None
        )
        for path in (FOOD, FUEL, PAY, "income.uncategorized", "expenses.uncategorized"):
            ledger.ensure_category_path(session, path, actor_token_id=None)
        user = User(email=f"retire_{uuid.uuid4().hex[:8]}@example.com")
        session.add(user)
        session.flush()
        token = ApiToken(
            user_id=user.id, name="op", token_hash=uuid.uuid4().hex, scopes=["read", "write"]
        )
        session.add(token)
        session.commit()
        return token.id


@pytest.fixture
def world(clean_db: None) -> uuid.UUID:
    return _world()


def _token(session: Session, token_id: uuid.UUID) -> ApiToken:
    token = session.get(ApiToken, token_id)
    assert token is not None
    return token


def _batch(
    rows: list[tuple[str, str, int]],
    *,
    status: core.Status = core.Status.POSTED,
    origin: core.Origin = core.Origin.IMPORT,
    category: str | None = None,
) -> tuple[datetime, list[uuid.UUID]]:
    """One import commit: ``rows`` are (account path, amount, days ago)."""
    with get_sessionmaker()() as session:
        ids: list[uuid.UUID] = []
        for path, amount, days_ago in rows:
            cat = category or (PAY if Decimal(amount) > 0 else FOOD)
            tx = ledger.create_flat_transaction(
                session,
                account_ref=path,
                category_ref=cat,
                amount=Decimal(amount),
                date=today() - timedelta(days=days_ago),
                payee_name=f"Synthetic Payee {uuid.uuid4().hex[:6]}",
                description=f"SYNTHETIC IMPORT {len(ids)}",
                requested_status=status,
                origin=origin,
                token=None,
                content_hash=(f"qif:{uuid.uuid4().hex}" if origin == core.Origin.IMPORT else None),
            )
            ids.append(tx.id)
        session.commit()
        stamp = session.get(Transaction, ids[0])
        assert stamp is not None
        return stamp.created_at, ids


def _balance(path: str) -> Decimal:
    with get_sessionmaker()() as session:
        acct = ledger.account_by_path(session, path)
        return ledger.account_balances(session, [acct.id]).get(acct.id, Decimal("0"))


def _exists(tx_id: uuid.UUID) -> bool:
    with get_sessionmaker()() as session:
        return session.get(Transaction, tx_id) is not None


def _plan(
    batches: list[datetime], account: str | None = CHECKING, rows: list[uuid.UUID] | None = None
) -> retired_rows.RetiredPlan:
    with get_sessionmaker()() as session:
        acct = retired_rows.resolve_account(session, account) if account else None
        return retired_rows.plan_purge(session, acct, batches, row_ids=rows or [])


def _purge(
    batches: list[datetime],
    account: str | None = CHECKING,
    *,
    rows: list[uuid.UUID] | None = None,
    unlink: bool = False,
    include_corrections: bool = False,
) -> dict[str, Any]:
    with get_sessionmaker()() as session:
        acct = retired_rows.resolve_account(session, account) if account else None
        summary = retired_rows.execute_purge(
            session,
            acct,
            batches,
            row_ids=rows or [],
            unlink=unlink,
            include_corrections=include_corrections,
            actor_token_id=None,
        )
        session.commit()
        return summary


def _cli(*args: str) -> Any:
    from purser.cli import app

    return CliRunner().invoke(app, ["admin", *args])


def _ledger_is_sound() -> None:
    """Postings sum to zero per live transaction, no posting outlives its
    transaction, and each account's newest stored running balance equals its
    live balance once the commit hook has run."""
    with get_sessionmaker()() as session:
        unbalanced = session.execute(
            text(
                "SELECT t.id FROM transactions t JOIN postings p ON p.transaction_id = t.id "
                "WHERE t.status IN ('pending','posted') GROUP BY t.id, p.currency "
                "HAVING SUM(p.amount) <> 0"
            )
        ).all()
        assert unbalanced == []
        orphans = session.execute(
            text(
                "SELECT count(*) FROM postings p LEFT JOIN transactions t "
                "ON t.id = p.transaction_id WHERE t.id IS NULL"
            )
        ).scalar_one()
        assert orphans == 0
        for acct in session.execute(select(Account).where(Account.is_virtual.is_(False))).scalars():
            newest = session.execute(
                text(
                    "SELECT balance FROM account_running_balances WHERE account_id = :a "
                    f"ORDER BY {balances.REGISTER_ORDER_DESC_SQL} LIMIT 1"
                ),
                {"a": acct.id},
            ).scalar_one_or_none()
            live = ledger.account_balances(session, [acct.id]).get(acct.id, Decimal("0"))
            assert Decimal(newest or 0) == live, acct.path


# --------------------------------------------------------------------------
# #846: an import whose rows were corrected
# --------------------------------------------------------------------------


class TestCorrectedImport:
    def test_the_issue_example(self, world: uuid.UUID) -> None:
        """Three rows; row 1 recategorized, row 2 converted to a transfer to
        the card. Refused twice over before; now one purge takes both chains,
        the card's leg included, and the dry run says how much leaves it."""
        checking0, card0 = _balance(CHECKING), _balance(CARD)
        batch, (r1, r2, r3) = _batch(
            [(CHECKING, "-12.00", 30), (CHECKING, "-250.00", 29), (CHECKING, "-30.00", 28)]
        )
        with get_sessionmaker()() as session:
            token = _token(session, world)
            ledger.update_transaction(session, tx_id=r1, token=token, category_ref=FUEL)
            ledger.update_transaction(session, tx_id=r2, token=token, category_ref=f"[{CARD}]")
            session.commit()
        assert _balance(CARD) == card0 + Decimal("250.00")

        plan = _plan([batch])
        refusal = plan.refusal(unlink=False) or ""
        assert "--include-corrections" in refusal and "2 selected row(s)" in refusal
        counts = plan.counts()
        assert counts["corrected_rows"] == 2 and counts["correction_rows"] == 4
        assert counts["transactions_deleted"] == 7
        assert plan.removal.person_corrected == sorted([r1, r2])
        assert len(plan.removal.converted_to_transfer) == 1
        changes = {e.account.path: e.change for e in plan.removal.effects.values()}
        assert changes == {CHECKING: Decimal("292.00"), CARD: Decimal("-250.00")}

        result = _cli("purge-retired-rows", CHECKING, "--batch", batch.isoformat())
        assert result.exit_code == 1
        assert "--include-corrections" in result.output
        result = _cli(
            "purge-retired-rows", CHECKING, "--batch", batch.isoformat(), "--include-corrections"
        )
        assert result.exit_code == 0, result.output
        assert "Dry run" in result.output
        assert f"{CARD}: 1 row(s); balance changes by -250.00" in result.output
        assert "1 converted to a transfer" in result.output
        assert "corrected by a person or an agent" in result.output

        result = _cli(
            "purge-retired-rows",
            CHECKING,
            "--batch",
            batch.isoformat(),
            "--include-corrections",
            "--apply",
        )
        assert result.exit_code == 0, result.output
        assert not any(_exists(r) for r in (r1, r2, r3))
        assert _balance(CHECKING) == checking0 and _balance(CARD) == card0
        with get_sessionmaker()() as session:
            left = session.execute(
                select(func.count()).select_from(Transaction).where(Transaction.origin != "system")
            ).scalar_one()
            assert left == 0
            assert session.execute(select(func.count()).select_from(Transaction)).scalar_one() == 0
            audited = session.execute(
                select(AuditLog).where(AuditLog.action == "account.purge_retired_rows")
            ).scalars()
            assert {row.entity_id for row in audited} == {
                ledger.account_by_path(session, CHECKING).id,
                ledger.account_by_path(session, CARD).id,
            }
            assert (
                session.execute(
                    select(func.count())
                    .select_from(Event)
                    .where(Event.type == "account.retired_rows_purged")
                ).scalar_one()
                == 2
            )
        _ledger_is_sound()

    def test_a_chain_corrected_twice_and_by_a_rule_goes_whole(self, world: uuid.UUID) -> None:
        batch, (row,) = _batch([(CHECKING, "-40.00", 10)])
        with get_sessionmaker()() as session:
            token = _token(session, world)
            head = ledger.update_transaction(session, tx_id=row, token=token, category_ref=FUEL)
            ledger.recategorize_posted(
                session,
                tx=head,
                category_id=ledger.account_by_path(session, FOOD).id,
                token=None,
                provenance={"rule": "synthetic"},
            )
            session.commit()
        before = _balance(CHECKING)
        summary = _purge([batch], include_corrections=True)
        assert summary["transactions_deleted"] == 5 and summary["corrected_rows"] == 1
        assert _balance(CHECKING) == before + Decimal("40.00")
        _ledger_is_sound()

    def test_a_row_named_by_a_later_correction_is_found(self, world: uuid.UUID) -> None:
        """--row takes the id of any row of the chain: the head a register
        shows, too."""
        _batch([(CARD, "-5.00", 3)], origin=core.Origin.HUMAN)
        with get_sessionmaker()() as session:
            opening = ledger.create_flat_transaction(
                session,
                account_ref=CARD,
                category_ref=ledger.ensure_category_path(
                    session, "income.opening_balances", actor_token_id=None
                ).path,
                amount=Decimal("-500.00"),
                date=today() - timedelta(days=60),
                payee_name="Opening balance",
                requested_status=core.Status.POSTED,
                origin=core.Origin.AGENT,
                token=None,
            )
            head = ledger.update_transaction(
                session, tx_id=opening.id, token=_token(session, world), amount=Decimal("-450.00")
            )
            session.commit()
            opening_id, head_id = opening.id, head.id
        before = _balance(CARD)
        with get_sessionmaker()() as session:
            reversal_id = session.execute(
                select(Transaction.id).where(Transaction.reverses_id == opening_id)
            ).scalar_one()
        refusal = _plan([], CARD, [reversal_id]).refusal(unlink=True) or ""
        assert f"row {reversal_id} is the reversal of row {opening_id}" in refusal
        plan = _plan([], CARD, [head_id])
        assert plan.removal.seeds == {opening_id}
        assert "--include-corrections" in (plan.refusal(unlink=False) or "")
        result = _cli(
            "purge-retired-rows", CARD, "--row", str(head_id), "--include-corrections", "--apply"
        )
        assert result.exit_code == 0, result.output
        assert not _exists(opening_id) and not _exists(head_id)
        assert _balance(CARD) == before + Decimal("450.00")
        _ledger_is_sound()


# --------------------------------------------------------------------------
# #846: transfers merged across accounts
# --------------------------------------------------------------------------


def _merge(token_id: uuid.UUID, outgoing: uuid.UUID, incoming: uuid.UUID) -> uuid.UUID:
    from purser import matching

    with get_sessionmaker()() as session:
        merged = matching.confirm_transfer(
            session, outgoing_id=outgoing, incoming_id=incoming, token=_token(session, token_id)
        )
        session.commit()
        return merged.id


class TestMergedTransfers:
    def test_all_accounts_takes_both_sides_and_restores_nothing(self, world: uuid.UUID) -> None:
        checking0, savings0 = _balance(CHECKING), _balance(SAVINGS)
        batch, (out_id, in_id, other) = _batch(
            [(CHECKING, "-100.00", 5), (SAVINGS, "100.00", 5), (SAVINGS, "7.00", 4)]
        )
        merged = _merge(world, out_id, in_id)

        # One account named: the savings side is outside, and comes back.
        single = _plan([batch], CHECKING)
        assert single.counts()["merged_transfers"] == 1
        assert single.counts()["rows_restored"] == 1
        assert "--unlink" in (single.refusal(unlink=False) or "")
        result = _cli("purge-retired-rows", CHECKING, "--batch", batch.isoformat(), "--unlink")
        assert result.exit_code == 0, result.output
        assert "outside rows restored on their own account: 1" in result.output
        assert f"it belongs to batch {batch.isoformat()}" in result.output

        # Every account: the whole import goes, the merge with it.
        whole = _plan([batch], None)
        assert whole.counts()["rows_restored"] == 0 and whole.refusal(unlink=False) is None
        result = _cli("purge-retired-rows", "--all-accounts", "--batch", batch.isoformat())
        assert result.exit_code == 0, result.output
        result = _cli(
            "purge-retired-rows", "--all-accounts", "--batch", batch.isoformat(), "--apply"
        )
        assert result.exit_code == 0, result.output
        assert not any(_exists(r) for r in (out_id, in_id, other, merged))
        assert (_balance(CHECKING), _balance(SAVINGS)) == (checking0, savings0)
        _ledger_is_sound()

    def test_the_other_side_restored_by_a_first_pass_goes_with_its_batch(
        self, world: uuid.UUID
    ) -> None:
        """Purging one account's batch restored the other side as a clone; a
        purge of that other batch then finds the clone through its original
        and takes it, so nothing is left over for a second hunt."""
        savings0 = _balance(SAVINGS)
        checking_batch, (out_id,) = _batch([(CHECKING, "-60.00", 9)])
        savings_batch, (in_id,) = _batch([(SAVINGS, "60.00", 9)])
        _merge(world, out_id, in_id)
        first = _purge([checking_batch], CHECKING, unlink=True)
        assert first["rows_restored"] == 1
        clone_id = uuid.UUID(first["restored"][0]["id"])
        assert _balance(SAVINGS) == savings0 + Decimal("60.00")

        plan = _plan([savings_batch], SAVINGS)
        assert plan.counts()["successors"] == 1 and plan.refusal(unlink=False) is None
        _purge([savings_batch], SAVINGS)
        assert not _exists(clone_id) and not _exists(in_id)
        assert _balance(SAVINGS) == savings0
        _ledger_is_sound()

    def test_a_merge_with_a_hand_entered_row_restores_it(self, world: uuid.UUID) -> None:
        batch, (out_id,) = _batch([(CHECKING, "-80.00", 4)])
        _hand, (in_id,) = _batch([(SAVINGS, "80.00", 4)], origin=core.Origin.HUMAN)
        _merge(world, out_id, in_id)
        savings_before = _balance(SAVINGS)
        summary = _purge([batch], unlink=True)
        assert summary["rows_restored"] == 1
        with get_sessionmaker()() as session:
            clone = session.get(Transaction, uuid.UUID(summary["restored"][0]["id"]))
            assert clone is not None and clone.status == "posted" and clone.origin == "human"
        assert _balance(SAVINGS) == savings_before
        _ledger_is_sound()

    def test_a_row_absorbed_into_a_converted_transfer_reverts_it(self, world: uuid.UUID) -> None:
        """A transfer converted from an outside row absorbed the batch row:
        its leg on the purged account stood for that row's bank line, so the
        transfer reverts to the row it was converted from (live again as it
        was), and the other account's balance does not move (#890)."""
        _hand, (outgoing,) = _batch([(CHECKING, "-45.00", 6)], origin=core.Origin.HUMAN)
        with get_sessionmaker()() as session:
            transfer = ledger.update_transaction(
                session, tx_id=outgoing, token=_token(session, world), category_ref=f"[{SAVINGS}]"
            )
            session.commit()
            transfer_id = transfer.id
            reversal_id = transfer.reverses_id
        savings_before = _balance(SAVINGS)
        batch, (incoming,) = _batch([(SAVINGS, "45.00", 6)])
        with get_sessionmaker()() as session:
            ledger.update_transaction(
                session, tx_id=incoming, token=_token(session, world), category_ref=f"[{CHECKING}]"
            )
            session.commit()
            row = session.get(Transaction, incoming)
            assert row is not None and row.status == "void" and row.superseded_by == transfer_id
        checking_before = _balance(CHECKING)
        plan = _plan([batch], SAVINGS)
        assert plan.removal.kept_holders == []
        assert [v.transfer.id for v in plan.removal.reverted] == [transfer_id]
        assert plan.counts()["transfers_reverted"] == 1
        assert plan.counts()["transactions_deleted"] == 3  # the row, the transfer, its reversal
        assert [(r.row.id, r.in_place) for r in plan.removal.restore] == [(outgoing, True)]
        assert "--unlink" in (plan.refusal(unlink=False) or "")
        _purge([batch], SAVINGS, unlink=True)
        assert not any(_exists(r) for r in (transfer_id, reversal_id, incoming))
        with get_sessionmaker()() as session:
            restored = session.get(Transaction, outgoing)
            assert restored is not None and restored.status == "posted"
            assert {p.account.path for p in restored.postings} == {CHECKING, FOOD}
        assert _balance(CHECKING) == checking_before
        assert _balance(SAVINGS) == savings_before - Decimal("45.00")
        _ledger_is_sound()


# --------------------------------------------------------------------------
# #846: a split backed by another account's row
# --------------------------------------------------------------------------


class TestSplitBacking:
    def test_the_backing_row_comes_back_on_its_account(self, world: uuid.UUID) -> None:
        batch, (row,) = _batch([(CHECKING, "-300.00", 8)])
        with get_sessionmaker()() as session:
            backer = _feed_row(session, SAVINGS, "200.00", days_ago=8).id
            session.commit()
        with get_sessionmaker()() as session:
            splits.split_transaction(
                session,
                tx_id=row,
                token=_token(session, world),
                lines=[
                    splits.LineInput(
                        target=f"[{SAVINGS}]", amount=Decimal("-200.00"), backing_ids=(backer,)
                    ),
                    splits.LineInput(target=FOOD, amount=Decimal("-100.00")),
                ],
            )
            session.commit()
        savings_before, checking_before = _balance(SAVINGS), _balance(CHECKING)
        plan = _plan([batch])
        assert plan.counts()["rows_restored"] == 1
        assert "--include-corrections" in (plan.refusal(unlink=True) or "")
        assert "--unlink" in (plan.refusal(unlink=False, include_corrections=True) or "")
        summary = _purge([batch], unlink=True, include_corrections=True)
        assert summary["rows_restored"] == 1
        assert not _exists(row)
        assert _balance(SAVINGS) == savings_before
        assert _balance(CHECKING) == checking_before + Decimal("300.00")
        _ledger_is_sound()


# --------------------------------------------------------------------------
# #847: hand-entered rows by id, and what --row refuses
# --------------------------------------------------------------------------


def _feed_row(session: Session, path: str, amount: str, days_ago: int = 1) -> Transaction:
    connection = Connection(provider="simplefin", status="active")
    session.add(connection)
    session.flush()
    fetch = RawFetch(
        connection_id=connection.id,
        content_hash=uuid.uuid4().hex,
        payload_enc=crypto.encrypt_json({"accounts": []}),
    )
    session.add(fetch)
    session.flush()
    return ledger.create_flat_transaction(
        session,
        account_ref=path,
        category_ref=FOOD,
        amount=Decimal(amount),
        date=today() - timedelta(days=days_ago),
        requested_status=core.Status.POSTED,
        origin=core.Origin.IMPORT,
        token=None,
        source_fetch_id=fetch.id,
        content_hash=f"feed-{uuid.uuid4().hex}",
    )


class TestHandEnteredRows:
    def test_an_old_form_opening_row_and_a_patch_row(self, world: uuid.UUID) -> None:
        with get_sessionmaker()() as session:
            ledger.ensure_category_path(session, "income.opening_balances", actor_token_id=None)
            session.commit()
        _o, (opening,) = _batch(
            [(CARD, "-500.00", 90)], origin=core.Origin.AGENT, category="income.opening_balances"
        )
        _p, (patch,) = _batch([(CARD, "-25.00", 80)], origin=core.Origin.HUMAN)
        before = _balance(CARD)
        result = _cli("purge-retired-rows", CARD, "--row", str(opening), "--row", str(patch))
        assert result.exit_code == 0, result.output
        assert f"{CARD}: 2 row(s); balance changes by 525.00" in result.output
        summary = _purge([], CARD, rows=[opening, patch])
        assert summary["transactions_deleted"] == 2
        assert _balance(CARD) == before + Decimal("525.00")
        _ledger_is_sound()

    def test_rows_that_belong_elsewhere_are_refused(self, world: uuid.UUID) -> None:
        with get_sessionmaker()() as session:
            feed = _feed_row(session, CHECKING, "-9.00")
            session.commit()
            feed_id = feed.id
        _b, (row,) = _batch([(CHECKING, "-10.00", 3)], origin=core.Origin.HUMAN)
        with get_sessionmaker()() as session:
            outcome = reconciliation.reconcile(
                session,
                account_id=ledger.account_by_path(session, CHECKING).id,
                as_of=today() - timedelta(days=1),
                statement_balance=Decimal("100.00"),
                token=_token(session, world),
            )
            session.commit()
            adjustment = outcome.adjustment_tx_id
        assert adjustment is not None
        plan = _plan([], CHECKING, [feed_id, adjustment, uuid.uuid4()])
        refusal = plan.refusal(unlink=True) or ""
        assert "bank-feed row" in refusal and "purge-feed-rows" in refusal
        assert "withdraw-reconciliation" in refusal
        assert "not found" in refusal
        assert "does not post to" in (_plan([], CARD, [row]).refusal(unlink=True) or "")
        with pytest.raises(RepairRefused):
            _purge([], CHECKING, rows=[feed_id])
        assert _exists(feed_id)


# --------------------------------------------------------------------------
# #847: withdrawing a reconciliation
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# #890: transfers that absorbed rows of the import; #891: complete lists
# --------------------------------------------------------------------------


def _convert(token_id: uuid.UUID, tx_id: uuid.UUID, target: str) -> uuid.UUID:
    """Convert a row to a transfer to ``target`` the way the register does;
    returns the transfer (a new one, or the one the row was absorbed into)."""
    with get_sessionmaker()() as session:
        transfer = ledger.update_transaction(
            session, tx_id=tx_id, token=_token(session, token_id), category_ref=f"[{target}]"
        )
        session.commit()
        return transfer.id


def _legs_on(path: str, tx_ids: list[uuid.UUID]) -> int:
    with get_sessionmaker()() as session:
        acct = ledger.account_by_path(session, path)
        return int(
            session.execute(
                text(
                    "SELECT count(*) FROM postings WHERE account_id = :a "
                    "AND transaction_id = ANY(:ids)"
                ),
                {"a": acct.id, "ids": tx_ids},
            ).scalar_one()
        )


class TestAbsorbedTransfers:
    def test_the_issue_example_reverts_each_transfer_and_names_it(self, world: uuid.UUID) -> None:
        """#890's example, twice: the card's bank rows (+200.00, +412.86) were
        converted to transfers from checking, and the old import's checking
        rows were absorbed into them. Retiring the import reverts both: the
        card rows are live again as they were, checking holds no leg of
        either, and the better import then counts the money once."""
        checking0, card0 = _balance(CHECKING), _balance(CARD)
        with get_sessionmaker()() as session:
            first = _feed_row(session, CARD, "200.00", days_ago=8).id
            second = _feed_row(session, CARD, "412.86", days_ago=5).id
            session.commit()
        transfers_ = [_convert(world, first, CHECKING), _convert(world, second, CHECKING)]
        card1 = _balance(CARD)
        batch, (old_a, old_b, plain) = _batch(
            [(CHECKING, "-200.00", 8), (CHECKING, "-412.86", 5), (CHECKING, "-9.00", 3)]
        )
        assert _convert(world, old_a, CARD) == transfers_[0]
        assert _convert(world, old_b, CARD) == transfers_[1]

        plan = _plan([batch], None)
        assert sorted(v.transfer.id for v in plan.removal.reverted) == sorted(transfers_)
        assert plan.removal.kept_transfers == [] and plan.removal.kept_holders == []
        card = next(e for e in plan.removal.effects.values() if e.account.path == CARD)
        assert card.change == 0
        result = _cli(
            "purge-retired-rows", "--all-accounts", "--batch", batch.isoformat(), "--unlink"
        )
        assert result.exit_code == 0, result.output
        assert "reverted to the rows they were made from" in result.output
        assert ": 2  -> undone (--unlink)" in result.output
        for transfer_id, amount, days in (
            (transfers_[0], "-200.00", 8),
            (transfers_[1], "-412.86", 5),
        ):
            on = (today() - timedelta(days=days)).isoformat()
            assert f"{CHECKING} {amount}  {on}  transfer {transfer_id} with {CARD}" in result.output
        assert "as it was before its conversion" in result.output

        result = _cli(
            "purge-retired-rows",
            "--all-accounts",
            "--batch",
            batch.isoformat(),
            "--unlink",
            "--apply",
        )
        assert result.exit_code == 0, result.output
        assert "2 transfers reverted" in result.output
        # The invariant: checking holds no row of the batch and no leg that
        # stood for one; every other account reads as before.
        assert not any(_exists(r) for r in (old_a, old_b, plain, *transfers_))
        assert _legs_on(CHECKING, [old_a, old_b, plain, *transfers_]) == 0
        assert _balance(CARD) == card1 == card0 + Decimal("612.86")
        assert _balance(CHECKING) == checking0
        with get_sessionmaker()() as session:
            for row_id in (first, second):
                row = session.get(Transaction, row_id)
                assert row is not None and row.status == "posted" and row.content_hash
        _ledger_is_sound()

        # The better import brings the checking side once.
        _batch([(CHECKING, "-200.00", 8), (CHECKING, "-412.86", 5)])
        assert _balance(CHECKING) == checking0 - Decimal("612.86")
        assert _balance(CARD) == card1

    def test_a_merged_transfer_that_absorbed_a_row_gives_back_its_originals(
        self, world: uuid.UUID
    ) -> None:
        """Purser merged the card's bank row with a hand-entered checking row
        (a manual row backs no leg), and then absorbed the import's checking
        row: the transfer goes and both originals come back on their own
        accounts, as a merged transfer of the set does."""
        from purser import matching

        with get_sessionmaker()() as session:
            bank = _feed_row(session, CARD, "80.00", days_ago=4)
            session.commit()
            bank_id = bank.id
        _hand, (hand_id,) = _batch([(CHECKING, "-80.00", 4)], origin=core.Origin.HUMAN)
        with get_sessionmaker()() as session:
            outgoing = session.get(Transaction, hand_id)
            incoming = session.get(Transaction, bank_id)
            assert outgoing is not None and incoming is not None
            merged = matching._merge_transfer_pair(
                session, outgoing=outgoing, incoming=incoming, token=None
            ).id
            session.commit()
        before = (_balance(CHECKING), _balance(CARD))
        batch, (old,) = _batch([(CHECKING, "-80.00", 4)])
        assert _convert(world, old, CARD) == merged

        result = _cli("purge-retired-rows", CHECKING, "--row", str(merged))
        assert result.exit_code == 1
        assert f"/transactions/{merged}/unlink-transfer" in result.output

        plan = _plan([batch])
        assert [v.made_by for v in plan.removal.reverted] == ["merge"]
        assert sorted(r.row.id for r in plan.removal.restore) == sorted([bank_id, hand_id])
        summary = _purge([batch], unlink=True)
        assert summary["transfers_reverted"] == 1 and summary["rows_restored"] == 2
        assert not _exists(merged) and not _exists(old)
        assert (_balance(CHECKING), _balance(CARD)) == before
        _ledger_is_sound()

    def test_a_transfer_typed_by_a_person_stays_and_is_named(self, world: uuid.UUID) -> None:
        """A transfer a person entered as one is its other side's only record:
        it stays as it was before the absorb, its leg unbacked again, and the
        dry run names it with the way to remove it."""
        with get_sessionmaker()() as session:
            typed = ledger.create_transfer(
                session,
                from_account_ref=CHECKING,
                to_account_ref=CARD,
                amount=Decimal("150.00"),
                date=today() - timedelta(days=7),
                requested_status=core.Status.POSTED,
                token=_token(session, world),
            ).id
            session.commit()
        before = (_balance(CHECKING), _balance(CARD))
        batch, (old,) = _batch([(CHECKING, "-150.00", 7)])
        assert _convert(world, old, CARD) == typed
        plan = _plan([batch])
        assert plan.removal.reverted == []
        [kept] = plan.removal.kept_transfers
        assert kept.transfer.id == typed and kept.made_by == "typed"
        assert f"--row {typed}" in (kept.reason or "")
        assert plan.refusal(unlink=False) is None
        result = _cli("purge-retired-rows", CHECKING, "--batch", batch.isoformat())
        assert result.exit_code == 0, result.output
        on = (today() - timedelta(days=7)).isoformat()
        assert "transfers that absorbed selected rows and STAY" in result.output
        assert f"{CHECKING} -150.00  {on}  transfer {typed} with {CARD}" in result.output
        _purge([batch])
        assert _exists(typed) and not _exists(old)
        assert (_balance(CHECKING), _balance(CARD)) == before
        _ledger_is_sound()

    def test_every_list_says_when_it_is_a_sample_and_full_prints_all(
        self, world: uuid.UUID
    ) -> None:
        """#891: twelve restored rows print as 10 of 12 with the way to see
        them all; --full lists every one, in the dry run and the apply."""
        count = 12
        batch, outgoing = _batch([(CHECKING, f"-{20 + n}.00", 3) for n in range(count)])
        _hand, incoming = _batch(
            [(SAVINGS, f"{20 + n}.00", 3) for n in range(count)], origin=core.Origin.HUMAN
        )
        for out_id, in_id in zip(outgoing, incoming, strict=True):
            _merge(world, out_id, in_id)
        args = ("purge-retired-rows", CHECKING, "--batch", batch.isoformat(), "--unlink")
        result = _cli(*args)
        assert result.exit_code == 0, result.output
        note = f"(showing 10 of {count}; --full lists every one)"
        assert f"outside rows restored on their own account: {count}" in result.output
        assert result.output.count(note) == 2  # the restored rows and the selected rows
        assert result.output.count(f"{SAVINGS}  ") == 10

        result = _cli(*args, "--full")
        assert result.exit_code == 0, result.output
        assert "showing" not in result.output
        assert result.output.count(f"{SAVINGS}  ") == count

        result = _cli(*args, "--apply")
        assert result.exit_code == 0, result.output
        assert f"Restored rows: {count}  {note}" in result.output


class TestUnbackedTransfers:
    def test_a_transfer_no_row_backs_on_the_purged_account_is_named(self, world: uuid.UUID) -> None:
        """#948's example: the card's bank row (+200.00 on day 8) became a
        transfer from checking, whose checking leg no row ever backed. The
        old import's checking rows span it, so the purge names it, with its
        account, date, amount and what to do; the replacement import would
        otherwise count that payment twice."""
        with get_sessionmaker()() as session:
            bank = _feed_row(session, CARD, "200.00", days_ago=8).id
            session.commit()
        transfer = _convert(world, bank, CHECKING)
        batch, _rows = _batch([(CHECKING, "-9.00", 10), (CHECKING, "-20.00", 3)])
        plan = _plan([batch])
        [leg] = plan.unbacked
        on = today() - timedelta(days=8)
        assert (leg.transfer_id, leg.account, leg.on, leg.amount, leg.other) == (
            transfer,
            CHECKING,
            on,
            Decimal("-200.0000"),
            CARD,
        )
        result = _cli("purge-retired-rows", CHECKING, "--batch", batch.isoformat())
        assert result.exit_code == 0, result.output
        assert "transfers that STAY with a leg on a purged account that no row backs" in (
            result.output
        )
        assert f"{CHECKING}  {on.isoformat()}  -200.00  transfer {transfer} with {CARD};" in (
            result.output
        )
        summary = _purge([batch])
        assert summary["unbacked_transfers"] == [str(transfer)]
        assert _exists(transfer)

    def test_outside_the_purged_dates_or_backed_it_is_not_named(self, world: uuid.UUID) -> None:
        """A transfer dated before the purged rows is not this import's
        business, and one whose checking leg a row backs is not unbacked."""
        with get_sessionmaker()() as session:
            early = _feed_row(session, CARD, "70.00", days_ago=40).id
            session.commit()
        _convert(world, early, CHECKING)
        with get_sessionmaker()() as session:
            backed = _feed_row(session, CARD, "55.00", days_ago=6).id
            session.commit()
        backed_transfer = _convert(world, backed, CHECKING)
        with get_sessionmaker()() as session:
            checking_row = _feed_row(session, CHECKING, "-55.00", days_ago=6).id
            session.commit()
        assert _convert(world, checking_row, CARD) == backed_transfer
        batch, _rows = _batch([(CHECKING, "-9.00", 10), (CHECKING, "-20.00", 3)])
        assert _plan([batch]).unbacked == []


class TestRowListsAreSampled:
    def test_rows_and_person_corrected_say_showing_n_of_m(self, world: uuid.UUID) -> None:
        """#952: --row with many ids prints the first ten of the named rows
        and of the rows a person corrected, with how many there are; --full
        lists every one."""
        count = 12
        _b, rows = _batch(
            [(CARD, f"-{30 + n}.00", 5) for n in range(count)], origin=core.Origin.HUMAN
        )
        with get_sessionmaker()() as session:
            for row in rows:
                ledger.update_transaction(
                    session, tx_id=row, token=_token(session, world), category_ref=FUEL
                )
            session.commit()
        args = ["purge-retired-rows", CARD, "--include-corrections"]
        for row in rows:
            args += ["--row", str(row)]
        note = f"(showing 10 of {count}; --full lists every one)"
        result = _cli(*args)
        assert result.exit_code == 0, result.output
        [named] = [line for line in result.output.splitlines() if line.startswith("Rows: ")]
        assert named.startswith(f"Rows: {count}: ") and named.endswith(note)
        assert sum(str(r) in named for r in rows) == 10
        [people] = [line for line in result.output.splitlines() if "corrected by a person" in line]
        assert people.endswith(note) and sum(str(r) in people for r in rows) == 10

        result = _cli(*args, "--full")
        assert result.exit_code == 0, result.output
        assert "showing" not in result.output
        [named] = [line for line in result.output.splitlines() if line.startswith("Rows: ")]
        assert all(str(r) in named for r in rows)


def _reconcile(token_id: uuid.UUID, path: str, days_ago: int, statement: str) -> uuid.UUID | None:
    with get_sessionmaker()() as session:
        outcome = reconciliation.reconcile(
            session,
            account_id=ledger.account_by_path(session, path).id,
            as_of=today() - timedelta(days=days_ago),
            statement_balance=Decimal(statement),
            token=_token(session, token_id),
        )
        session.commit()
        return outcome.adjustment_tx_id


def _withdraw(
    days_ago: int,
    *,
    later: reconciliation_withdraw.Later = "refuse",
    include_reviewed: bool = False,
    path: str = CARD,
) -> dict[str, Any]:
    with get_sessionmaker()() as session:
        account = reconciliation_withdraw.resolve_account(session, path)
        summary = reconciliation_withdraw.execute_withdraw(
            session,
            account,
            today() - timedelta(days=days_ago),
            later=later,
            include_reviewed=include_reviewed,
            unlink=False,
            actor_token_id=None,
        )
        session.commit()
        return summary


def _marker(path: str) -> date | None:
    with get_sessionmaker()() as session:
        return ledger.account_by_path(session, path).reconciled_through


class TestWithdrawReconciliation:
    def test_the_issue_example(self, world: uuid.UUID) -> None:
        """A card reconciled to 0 on day -30 with an adjustment of -4,000 and
        an agent's opening row: withdrawing the claim and removing the row
        take both plugs out."""
        _f, _rows = _batch([(CARD, "-50.00", 10)])
        adjustment = _reconcile(world, CARD, 30, "4000.00")  # owed 4,000
        assert adjustment is not None
        assert _balance(CARD) == Decimal("-4050.00")
        result = _cli("withdraw-reconciliation", CARD)
        assert result.exit_code == 0 and "Reconciliations, newest first" in result.output
        result = _cli("withdraw-reconciliation", CARD, "--as-of", str(today() - timedelta(30)))
        assert result.exit_code == 0, result.output
        assert "adjustment -4000.00" in result.output
        assert f"{CARD}: 1 row(s); balance changes by 4000.00" in result.output
        assert _balance(CARD) == Decimal("-4050.00")  # a dry run
        summary = _withdraw(30)
        assert summary["reconciliations_withdrawn"] == 1
        assert summary["reconciled_through"] is None
        assert not _exists(adjustment)
        assert _balance(CARD) == Decimal("-50.00") and _marker(CARD) is None
        with get_sessionmaker()() as session:
            assert session.execute(select(AccountReconciliation)).first() is None
            row = session.execute(
                select(AuditLog).where(AuditLog.action == "account.reconciliation_withdraw")
            ).scalar_one()
            assert row.before_after["before"]["withdrawn"][0]["adjustment"] == "-4000.0000"
            event = session.execute(
                select(Event).where(Event.type == "account.reconciliation_withdrawn")
            ).scalar_one()
            assert event.payload["adjustment_tx_id"] == str(adjustment)
        _ledger_is_sound()

    def test_later_reconciliations_refuse_include_or_keep(self, world: uuid.UUID) -> None:
        _batch([(CARD, "-50.00", 40)])
        _reconcile(world, CARD, 30, "100.00")  # adjustment -50
        _batch([(CARD, "-20.00", 15)])
        _reconcile(world, CARD, 10, "200.00")  # adjustment -80
        with get_sessionmaker()() as session:
            account = reconciliation_withdraw.resolve_account(session, CARD)
            plan = reconciliation_withdraw.plan_withdraw(session, account, today() - timedelta(30))
            assert "--include-later" in (plan.refusal(include_reviewed=False, unlink=False) or "")
            kept = reconciliation_withdraw.plan_withdraw(
                session, account, today() - timedelta(30), later="keep"
            )
            (effect,) = kept.removal.effects.values()
            (predicted,) = effect.reconciliations
            assert predicted.difference_now == 0
            assert predicted.difference_after == Decimal("50.00")
        result = _cli("withdraw-reconciliation", CARD, "--as-of", str(today() - timedelta(30)))
        assert result.exit_code == 1 and "--include-later" in result.output

        summary = _withdraw(30, later="keep")
        assert summary["kept_later"] == [str(today() - timedelta(10))]
        assert _marker(CARD) == today() - timedelta(10)
        with get_sessionmaker()() as session:
            (check,) = reconciliation.history(session, ledger.account_by_path(session, CARD).id)
            assert check.difference == predicted.difference_after  # the dry run was exact
        summary = _withdraw(10)
        assert _marker(CARD) is None
        assert _balance(CARD) == Decimal("-70.00")
        _ledger_is_sound()

    def test_include_later_withdraws_newest_first(self, world: uuid.UUID) -> None:
        _batch([(CARD, "-50.00", 40)])
        first = _reconcile(world, CARD, 30, "100.00")
        second = _reconcile(world, CARD, 10, "300.00")
        summary = _withdraw(30, later="include")
        assert [w["as_of"] for w in summary["withdrawn"]] == [
            str(today() - timedelta(10)),
            str(today() - timedelta(30)),
        ]
        assert not _exists(first) and not _exists(second)  # type: ignore[arg-type]
        assert _balance(CARD) == Decimal("-50.00") and _marker(CARD) is None

    def test_an_accepted_or_explained_adjustment_needs_include_reviewed(
        self, world: uuid.UUID
    ) -> None:
        _batch([(CARD, "-50.00", 40)])
        accepted = _reconcile(world, CARD, 30, "100.00")
        assert accepted is not None
        with get_sessionmaker()() as session:
            reconciliation.accept_adjustment(
                session, tx_id=accepted, token=_token(session, world), note="checked"
            )
            session.commit()
        with pytest.raises(RepairRefused, match="accepted"):
            _withdraw(30)
        _withdraw(30, include_reviewed=True)
        assert not _exists(accepted)

        explained = _reconcile(world, CARD, 20, "120.00")
        assert explained is not None
        with get_sessionmaker()() as session:
            ledger.update_transaction(
                session, tx_id=explained, token=_token(session, world), category_ref=FUEL
            )
            session.commit()
        with pytest.raises(RepairRefused, match="explained"):
            _withdraw(20)
        summary = _withdraw(20, include_reviewed=True)
        assert summary["transactions_deleted"] == 3  # the adjustment and its correction
        assert _balance(CARD) == Decimal("-50.00")
        _ledger_is_sound()

    def test_a_clean_reconcile_has_no_adjustment(self, world: uuid.UUID) -> None:
        _batch([(CARD, "-50.00", 40)])
        assert _reconcile(world, CARD, 30, "50.00") is None
        summary = _withdraw(30)
        assert summary["transactions_deleted"] == 0 and summary["reconciliations_withdrawn"] == 1
        assert _marker(CARD) is None


# --------------------------------------------------------------------------
# The bank comparison of feed-era rows: a starting balance gives way
# --------------------------------------------------------------------------


def _fed_account() -> tuple[uuid.UUID, uuid.UUID]:
    """A mapped checking account: three feed rows in the last three weeks and
    a bank balance of 1,000.00 in the latest fetch; its starting balance is
    set. Returns the account and the fetch."""
    with get_sessionmaker()() as session:
        connection = Connection(provider="simplefin", status="active")
        session.add(connection)
        session.flush()
        account = ledger.create_account(
            session,
            name="Fed R",
            type_="checking",
            path="assets.fed_r",
            connection_id=connection.id,
            external_id="EXT-FED-R",
            actor_token_id=None,
        )
        fetch = RawFetch(
            connection_id=connection.id,
            content_hash=uuid.uuid4().hex,
            payload_enc=crypto.encrypt_json(
                {
                    "accounts": [
                        {
                            "id": "EXT-FED-R",
                            "name": "Synthetic",
                            "currency": "USD",
                            "balance": "1000.00",
                            "balance-date": int(
                                datetime.combine(today(), datetime.min.time()).timestamp()
                            ),
                        }
                    ]
                }
            ),
        )
        session.add(fetch)
        session.flush()
        for days_ago, amount in ((20, "-40.00"), (12, "-60.00"), (3, "250.00")):
            ledger.create_flat_transaction(
                session,
                account_ref=str(account.id),
                category_ref=FOOD if Decimal(amount) < 0 else PAY,
                amount=Decimal(amount),
                date=today() - timedelta(days=days_ago),
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                source_fetch_id=fetch.id,
                content_hash=f"feed-{uuid.uuid4().hex}",
            )
        outcome = starting_balance.set_from_bank(
            session, account_id=account.id, actor_token_id=None
        )
        assert outcome.status == "set"
        session.commit()
        return account.id, fetch.id


def _feed_era(account_id: uuid.UUID) -> dict[str, Any]:
    """Every balance from the starting balance's horizon on, and the bank
    comparison's two ledger sums."""
    with get_sessionmaker()() as session:
        sb = session.get(AccountStartingBalance, account_id)
        assert sb is not None
        days = [sb.horizon + timedelta(days=n) for n in range((today() - sb.horizon).days + 1)]
        sums = reconciliation.ledger_balances(session, [(account_id, d) for d in days])
        posted, pending, _ = drift._ledger_sums(session, [account_id])[account_id]
        return {"series": sums, "compare": (posted, pending)}


class TestStartingBalanceGivesWay:
    def test_removing_older_history_leaves_the_feed_era_unchanged(self, world: uuid.UUID) -> None:
        account_id, _fetch = _fed_account()
        with get_sessionmaker()() as session:
            entry0 = Decimal(session.get(AccountStartingBalance, account_id).amount)  # type: ignore[union-attr]
        before = _feed_era(account_id)
        # Older history arrives (a text export), with a hand patch row and a
        # reconciliation in the pre-feed past; the importer reseats.
        batch, ids = _batch(
            [("assets.fed_r", "-15.00", 90), ("assets.fed_r", "500.00", 60)], category=PAY
        )
        with get_sessionmaker()() as session:
            starting_balance.reseat_all(session)
            ledger.update_transaction(
                session, tx_id=ids[0], token=_token(session, world), category_ref=FUEL
            )
            session.commit()
        assert _feed_era(account_id) == before
        plan = _plan([batch], "assets.fed_r")
        (effect,) = plan.removal.effects.values()
        assert effect.change == 0 and effect.starting_balance is not None
        assert effect.starting_balance.amount_after == entry0
        result = _cli(
            "purge-retired-rows",
            "assets.fed_r",
            "--batch",
            batch.isoformat(),
            "--include-corrections",
        )
        assert result.exit_code == 0, result.output
        assert "bank comparison: unchanged" in result.output
        assert "starting balance gives way" in result.output

        summary = _purge([batch], "assets.fed_r", include_corrections=True)
        assert len(summary["starting_balances"]) == 1
        assert _feed_era(account_id) == before
        with get_sessionmaker()() as session:
            sb = session.get(AccountStartingBalance, account_id)
            assert sb is not None and Decimal(sb.amount) == entry0
        _ledger_is_sound()

    def test_without_a_starting_balance_the_change_is_stated(self, world: uuid.UUID) -> None:
        batch, _ids = _batch([(CHECKING, "-15.00", 90), (CHECKING, "500.00", 60)])
        plan = _plan([batch])
        (effect,) = plan.removal.effects.values()
        assert effect.starting_balance is None
        assert effect.change == Decimal("-485.00")
        assert effect.earliest == today() - timedelta(days=90)


# --------------------------------------------------------------------------
# #923: an import's own entries on equity go with it
# --------------------------------------------------------------------------

OPENING_QIF = """!Account
NChecking
TBank
^
!Type:Bank
D1/2/2024
T1000.00
POpening Balance
L[Checking]
^
D1/10/2024
T-100.00
PSynthetic Grocer
LFood
^
"""


def _ledger_rows() -> list[str]:
    """Every transaction and posting, as text: the ledger to compare."""
    with get_sessionmaker()() as session:
        return sorted(
            session.execute(
                text(
                    "SELECT t.id || ' ' || t.status || ' ' || p.account_id || ' ' || p.amount "
                    "FROM transactions t JOIN postings p ON p.transaction_id = t.id"
                )
            ).scalars()
        )


def _only_batch() -> datetime:
    with get_sessionmaker()() as session:
        (stamp,) = set(
            session.execute(
                select(Transaction.created_at).where(
                    Transaction.origin == core.Origin.IMPORT.value,
                    Transaction.source_fetch_id.is_(None),
                )
            ).scalars()
        )
        return stamp


class TestImportEquityEntries:
    def test_a_qif_import_with_an_opening_balance_is_retired_whole(self, world: uuid.UUID) -> None:
        """The issue's case: an opening balance (equity.opening_balances since
        #860) and one expense. Refused before, naming a trade's cash; now the
        opening balance goes with its import and the ledger is as before."""
        before = _ledger_rows()
        with get_sessionmaker()() as session:
            result = qif_import.import_qif(
                session,
                content=OPENING_QIF,
                account_map={"Checking": CHECKING},
                category_map={"Food": FOOD},
                token=None,
            )
            session.commit()
        assert result["opening_balances"] == 1
        assert _balance(CHECKING) == Decimal("900.00")
        stamp = _only_batch()

        plan = _plan([stamp])
        assert plan.removal.blocked == []
        assert len(plan.removal.import_equity) == 1
        dry = _cli("purge-retired-rows", CHECKING, "--batch", stamp.isoformat())
        assert dry.exit_code == 0, dry.output
        assert "securities trade's cash" not in dry.output
        assert "the import's own entries on equity (opening balances, investment cash): 1" in (
            dry.output
        )
        assert f"{CHECKING}: 2 row(s); balance changes by -900.00" in dry.output

        done = _cli("purge-retired-rows", CHECKING, "--batch", stamp.isoformat(), "--apply")
        assert done.exit_code == 0, done.output
        assert _ledger_rows() == before
        assert _balance(CHECKING) == 0
        _ledger_is_sound()

    def test_under_a_starting_balance_the_feed_era_is_unchanged(self, world: uuid.UUID) -> None:
        """An account with a starting balance from the bank and an imported
        opening balance before it: the starting balance gives way to the
        removed opening balance, so every balance from its horizon on (and
        the bank comparison) is what it was."""
        account_id, _fetch = _fed_account()
        with get_sessionmaker()() as session:
            entry0 = Decimal(session.get(AccountStartingBalance, account_id).amount)  # type: ignore[union-attr]
        before = _feed_era(account_id)
        with get_sessionmaker()() as session:
            opening = ledger.opening_balances_account(session)
            row = ledger.create_flat_transaction(
                session,
                account_ref=str(account_id),
                category_ref=str(opening.id),
                amount=Decimal("700.00"),
                date=today() - timedelta(days=120),
                description="Opening balance",
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=f"qif:{uuid.uuid4().hex}",
                system_leg=True,
            )
            starting_balance.reseat_all(session)
            session.commit()
            stamp = row.created_at
        assert _feed_era(account_id) == before

        plan = _plan([stamp], "assets.fed_r")
        assert plan.removal.blocked == []
        (effect,) = plan.removal.effects.values()
        assert effect.change == 0 and effect.starting_balance is not None
        assert effect.starting_balance.amount_after == entry0
        summary = _purge([stamp], "assets.fed_r")
        assert summary["transactions_deleted"] == 1
        assert _feed_era(account_id) == before
        with get_sessionmaker()() as session:
            sb = session.get(AccountStartingBalance, account_id)
            assert sb is not None and Decimal(sb.amount) == entry0
        _ledger_is_sound()

    def test_an_equity_leg_no_import_booked_is_still_refused(self, world: uuid.UUID) -> None:
        """A row of the batch that a person marked as a securities trade: the
        leg on equity.securities is the person's, not the import's, and
        stays protected; the refusal says what it is."""
        with get_sessionmaker()() as session:
            account = ledger.create_account(
                session,
                name="Brokerage R",
                type_="brokerage",
                path="assets.brokerage_r",
                actor_token_id=None,
            )
            account.holdings_source = "feed"
            session.commit()
        stamp, (row,) = _batch([("assets.brokerage_r", "-250.00", 10)])
        with get_sessionmaker()() as session:
            ledger.update_transaction(
                session, tx_id=row, token=_token(session, world), securities_trade=True
            )
            session.commit()
        plan = _plan([stamp], "assets.brokerage_r")
        refusal = plan.refusal(unlink=True, include_corrections=True) or ""
        assert "equity.securities that no import booked itself" in refusal
        assert plan.removal.import_equity == []
        with pytest.raises(RepairRefused):
            _purge([stamp], "assets.brokerage_r", include_corrections=True, unlink=True)
        assert _exists(row)

    def test_a_move_opening_balances_batch_alone_is_refused(self, world: uuid.UUID) -> None:
        """``move-opening-balances`` writes its replacements as ``import``
        rows of a batch of their own. That batch alone would take the
        replacements and leave each original and its reversal standing, so
        it refuses and names the import that holds them; that import's
        batch with --include-corrections takes the whole chain."""
        from purser.admin import opening_balances

        with get_sessionmaker()() as session:
            ledger.ensure_category_path(session, "income.opening_balances", actor_token_id=None)
            session.commit()
        before = _ledger_rows()
        stamp, (opening, _second) = _batch(
            [(CHECKING, "1000.00", 400), (CHECKING, "-25.00", 390)],
            category="income.opening_balances",
        )
        opening_balances.run_move(execute=True)
        assert _balance(CHECKING) == Decimal("975.00")
        with get_sessionmaker()() as session:
            batches = retired_rows.list_batches(session, None)
        (moved,) = [b for b in batches if b.created_at != stamp]
        assert opening_balances.ACTION in moved.provenance

        plan = _plan([moved.created_at], None)
        refusal = plan.refusal(unlink=True, include_corrections=True) or ""
        assert "correct rows outside them" in refusal
        assert stamp.isoformat() in refusal and "--include-corrections" in refusal
        with pytest.raises(RepairRefused, match="correct rows outside them"):
            _purge([moved.created_at], None, include_corrections=True, unlink=True)
        assert _balance(CHECKING) == Decimal("975.00")

        plan = _plan([stamp], None)
        assert plan.refusal(unlink=True, include_corrections=True) is None
        # Both rows were booked to the old category, so the move corrected both.
        assert plan.counts()["transactions_deleted"] == 6
        _purge([stamp], None, include_corrections=True, unlink=True)
        assert not _exists(opening)
        assert _ledger_rows() == before
        _ledger_is_sound()

    def test_a_person_amended_import_entry_goes_with_its_chain(self, world: uuid.UUID) -> None:
        """A person corrected the amount of an import's investment cash row
        (on equity.securities): the correction is of the import's own entry,
        so it goes with it, like any correction, with --include-corrections."""
        with get_sessionmaker()() as session:
            ledger.create_account(
                session,
                name="Brokerage A",
                type_="brokerage",
                path="assets.brokerage_a",
                actor_token_id=None,
            )
            session.commit()
        before = _ledger_rows()
        with get_sessionmaker()() as session:
            securities = ledger.securities_account(session)
            row = ledger.create_flat_transaction(
                session,
                account_ref="assets.brokerage_a",
                category_ref=str(securities.id),
                amount=Decimal("-1000.00"),
                date=today() - timedelta(days=60),
                description="Securities",
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=f"quicken:{uuid.uuid4().hex}",
                system_leg=True,
            )
            session.commit()
            stamp, row_id = row.created_at, row.id
        with get_sessionmaker()() as session:
            ledger.update_transaction(
                session, tx_id=row_id, token=_token(session, world), amount=Decimal("-999.00")
            )
            session.commit()

        plan = _plan([stamp], "assets.brokerage_a")
        assert plan.removal.blocked == []
        assert plan.removal.person_corrected == [row_id]
        assert "--include-corrections" in (plan.refusal(unlink=True) or "")
        _purge([stamp], "assets.brokerage_a", include_corrections=True)
        assert _ledger_rows() == before
        _ledger_is_sound()

    def test_a_quicken_import_with_investment_cash_is_retired(
        self, admin_client: Any, tmp_path: Any
    ) -> None:
        """One request of the Quicken data file: the register half's opening
        balance on checking, and the investment half's cash (an opening
        balance, a buy and a sell against equity.securities, a withdrawal).
        Its batch is retired whole; the holdings it recorded stay."""
        import json

        from tests import quicken_investment_store as store

        y = today().year - 2
        file = store.InvestmentStore(tmp_path / "data")
        brokerage = file.add_account("Example Brokerage", "BROKERAGENORMAL")
        checking = file.add_account("Everyday Checking", "CHECKING")
        fund = file.add_security("EXAMPLE FUND R", "EXR")
        withdrawal = file.add_category("Withdrawal", store.EXPENSE)
        file.add_cash(checking, date(y, 1, 2), "500.00", opening=True)
        file.add_cash(brokerage, date(y, 1, 3), "1000.00", opening=True)
        file.add_action(brokerage, fund, date(y, 1, 10), store.BUY, units="10", amount="-1000")
        file.add_action(brokerage, fund, date(y, 3, 10), store.SELL, units="-4", amount="480")
        file.add_cash(brokerage, date(y, 4, 1), "-80.00", category=withdrawal, payee="Example")
        file.add_quote(fund, date(y, 1, 10), "100")
        file.add_quote(fund, date(y, 3, 10), "120")
        path = file.close()
        request = {
            "account_map": {
                "Everyday Checking": {"create": {"type": "checking", "path": "assets.everyday_r"}},
                "Example Brokerage": {"create": {"type": "brokerage", "path": "assets.invest_r"}},
            },
            "investments": {},
        }
        before = _ledger_rows()
        with path.open("rb") as handle:
            resp = admin_client.post(
                "/import/quicken",
                files={"file": ("data", handle, "application/octet-stream")},
                data={"request": json.dumps(request)},
            )
        assert resp.status_code == 200, resp.text
        assert _balance("assets.invest_r") == Decimal("400.00")
        with get_sessionmaker()() as session:
            on_equity = set(
                session.execute(
                    select(Account.path)
                    .join(Posting, Posting.account_id == Account.id)
                    .where(Account.type == "equity")
                ).scalars()
            )
            events = session.execute(text("SELECT count(*) FROM position_events")).scalar_one()
        assert on_equity == {"equity.opening_balances", "equity.securities"}
        assert events > 0
        stamp = _only_batch()

        plan = _plan([stamp], None)
        assert plan.removal.blocked == [], plan.removal.blocked
        dry = _cli("purge-retired-rows", "--all-accounts", "--batch", stamp.isoformat())
        assert dry.exit_code == 0, dry.output
        assert "the holdings an investment import recorded" in dry.output
        done = _cli(
            "purge-retired-rows",
            "--all-accounts",
            "--batch",
            stamp.isoformat(),
            "--include-corrections",
            "--unlink",
            "--apply",
        )
        assert done.exit_code == 0, done.output
        assert _ledger_rows() == before
        assert _balance("assets.invest_r") == 0 and _balance("assets.everyday_r") == 0
        with get_sessionmaker()() as session:
            kept = session.execute(text("SELECT count(*) FROM position_events")).scalar_one()
        assert kept == events  # only ledger rows go
        _ledger_is_sound()


# --------------------------------------------------------------------------
# Property: a purge leaves every account as it was before the import
# --------------------------------------------------------------------------

_amounts = st.decimals(
    min_value=Decimal("-999.99"),
    max_value=Decimal("999.99"),
    places=2,
    allow_nan=False,
    allow_infinity=False,
).filter(lambda d: d != 0)
# "absorbed": the card's bank row for the same money was converted to a
# transfer from checking before the import, and the batch row was absorbed
# into it (#890).
_ops = st.sampled_from(["none", "recategorize", "twice", "to_card", "to_savings", "absorbed"])


class TestProperty:
    @settings(
        max_examples=12,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    @given(rows=st.lists(st.tuples(_amounts, _ops), min_size=1, max_size=6))
    def test_purge_restores_every_balance(
        self, migrated_engine: Engine, rows: list[tuple[Decimal, str]]
    ) -> None:
        reset_db(migrated_engine)
        token_id = _world()
        _batch([(CHECKING, "1000.00", 100), (CARD, "-200.00", 100)], origin=core.Origin.HUMAN)
        with get_sessionmaker()() as session:
            bank = [
                _feed_row(session, CARD, str(-a), days_ago=50 - n).id
                for n, (a, op) in enumerate(rows)
                if op == "absorbed"
            ]
            session.commit()
        before = {p: _balance(p) for p in (CHECKING, CARD, SAVINGS)}
        for bank_id in bank:
            _convert(token_id, bank_id, CHECKING)
        batch, ids = _batch([(CHECKING, str(a), 50 - n) for n, (a, _op) in enumerate(rows)])
        with get_sessionmaker()() as session:
            token = _token(session, token_id)
            for tx_id, (_amount, op) in zip(ids, rows, strict=True):
                if op == "absorbed":
                    ledger.update_transaction(
                        session, tx_id=tx_id, token=token, category_ref=f"[{CARD}]"
                    )
                elif op == "recategorize":
                    ledger.update_transaction(session, tx_id=tx_id, token=token, category_ref=FUEL)
                elif op == "twice":
                    head = ledger.update_transaction(
                        session, tx_id=tx_id, token=token, category_ref=FUEL
                    )
                    ledger.update_transaction(
                        session, tx_id=head.id, token=token, category_ref=FOOD
                    )
                elif op in ("to_card", "to_savings"):
                    target = CARD if op == "to_card" else SAVINGS
                    ledger.update_transaction(
                        session, tx_id=tx_id, token=token, category_ref=f"[{target}]"
                    )
            session.commit()
        plan = _plan([batch])
        summary = _purge([batch], include_corrections=True, unlink=True)
        assert {k: summary[k] for k in plan.counts()} == plan.counts()
        assert {p: _balance(p) for p in (CHECKING, CARD, SAVINGS)} == before
        # Nothing on checking stood for a row of the batch any more.
        assert _legs_on(CHECKING, [*ids, *(uuid.UUID(t) for t in summary["reverted"])]) == 0
        _ledger_is_sound()
