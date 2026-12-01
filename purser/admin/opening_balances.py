"""``purser admin move-opening-balances`` (issue #860, decision 173): move the
opening balances earlier file imports booked to the category
``income.opening_balances`` onto the system account
``equity.opening_balances``, where imports book them now.

Until #860 a QIF or Quicken opening balance was booked to a category, so each
account's opening balance counted as income in its first year (a card's or a
loan's as negative income). Those rows stay as they are until a person runs
this: nothing rewrites them silently, and a posted row is never edited.

Which rows: posted chain heads (no correction replaced them) that an import
created (``origin = import``) with exactly two legs, one on a real account and
one on ``income.opening_balances``. Rows a person or an agent booked there by
hand, and rows a later correction already moved, are left alone.

How: each is corrected through the ledger's reversal pair, as any posted row
is. The reversal is dated the row's own date, so the income of that year
nets to zero; the replacement books the same amount on the same account and
date against ``equity.opening_balances``. No balance of the account changes,
and the original keeps its content hash, so importing the same file again
still creates nothing. Audited ``transaction.opening_balance_moved``.

A row on a closed account is refused by the ledger (a closed account is
read-only) and reported: reopen the account, run this again, close it.

Dry run by default; ``--yes`` writes, every row in its own savepoint.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import typer
from sqlalchemy import exists, select
from sqlalchemy.orm import Session, aliased

from purser import ledger as ledger_service
from purser.core import ledger as core
from purser.ledger import LedgerError, NotFoundError
from purser.models import Account, Posting, Transaction
from purser.qif_import import LEGACY_OPENING_BALANCE_CATEGORY

ACTION = "transaction.opening_balance_moved"


@dataclass(frozen=True)
class Candidate:
    transaction: Transaction
    account: Account
    amount: Decimal


def candidates(session: Session) -> list[Candidate]:
    """The imported opening balances still on the old category, oldest first."""
    try:
        legacy = ledger_service.account_by_path(session, LEGACY_OPENING_BALANCE_CATEGORY)
    except NotFoundError:
        return []
    later = aliased(Transaction)
    rows = session.execute(
        select(Transaction)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == legacy.id,
            Transaction.status == core.Status.POSTED.value,
            Transaction.origin == core.Origin.IMPORT.value,
            Transaction.superseded_by.is_(None),
            ~exists().where(later.reverses_id == Transaction.id),
        )
        .order_by(Transaction.date, Transaction.id)
    ).scalars()
    out: list[Candidate] = []
    for tx in rows:
        real = [p for p in tx.postings if not p.account.is_virtual]
        virtual = [p for p in tx.postings if p.account.is_virtual]
        if len(tx.postings) != 2 or len(real) != 1 or len(virtual) != 1:
            continue
        if virtual[0].account_id != legacy.id:
            continue
        out.append(Candidate(tx, real[0].account, Decimal(real[0].amount)))
    return out


def move(session: Session, candidate: Candidate) -> Transaction:
    """Correct one row onto ``equity.opening_balances``; returns the
    replacement. Raises ``LedgerError`` when the ledger refuses it."""
    opening = ledger_service.opening_balances_account(session)
    tx = candidate.transaction
    currency = candidate.account.currency.strip()
    amount = core.quantize(candidate.amount)
    return ledger_service.reverse_and_replace_with_specs(
        session,
        tx=tx,
        token=None,
        replacement_specs=[
            core.PostingSpec(account_id=candidate.account.id, amount=amount, currency=currency),
            core.PostingSpec(account_id=opening.id, amount=-amount, currency=currency),
        ],
        date=tx.date,
        origin=core.Origin.IMPORT,
        action=ACTION,
        audit_extra={
            "reason": "opening_balance_not_income",
            "from": LEGACY_OPENING_BALANCE_CATEGORY,
            "to": ledger_service.OPENING_PATH,
        },
    )


def run_move(*, execute: bool) -> None:
    from purser import networth
    from purser.db import get_sessionmaker

    moved: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    with get_sessionmaker()() as session:
        found = candidates(session)
        for candidate in found:
            where = {
                "account": candidate.account.path,
                "date": candidate.transaction.date.isoformat(),
                "amount": str(core.quantize(candidate.amount)),
            }
            if not execute:
                moved.append(where)
                continue
            try:
                with session.begin_nested():
                    move(session, candidate)
            except LedgerError as exc:
                refused.append({**where, "reason": str(exc)})
                continue
            moved.append(where)
        if execute:
            session.commit()
    if execute and moved:
        networth.consume_watermark()

    verb = "Moved" if execute else "Would move"
    typer.echo(
        f"{verb} {len(moved)} imported opening balance(s) from "
        f"{LEGACY_OPENING_BALANCE_CATEGORY} to {ledger_service.OPENING_PATH}."
    )
    for row in moved:
        typer.echo(f"  {row['date']}  {row['account']}  {row['amount']}")
    for row in refused:
        typer.echo(f"  refused {row['date']}  {row['account']}: {row['reason']}")
    if not execute:
        typer.echo("Dry run: nothing was written. Re-run with --yes to move them.")
    if refused:
        raise typer.Exit(1)
