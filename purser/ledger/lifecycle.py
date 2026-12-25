"""Account close and reopen (DESIGN §3.4). Apart from accounts because a
close posts its balancing adjustment through tx_create."""

import uuid
from datetime import UTC, datetime, time
from datetime import date as date_type
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purser import audit, balances, clock, events, locks
from purser.core import ledger as core
from purser.ledger.accounts import (
    ensure_category_path,
    get_account,
    refuse_system_account,
    refuse_system_path,
)
from purser.ledger.errors import LedgerError, refuse_out_of_range
from purser.ledger.reporting import account_balances
from purser.ledger.tx_create import create_flat_transaction
from purser.models import Account, ApiToken, Posting, Schedule, Transaction


def _resolve_adjustment_category(
    session: Session, ref: str, *, actor_token_id: uuid.UUID | None
) -> Account:
    """The category the caller named for the closing adjustment: a UUID
    resolves to an existing category; anything else is an ltree path, created
    if absent. There is no default: ``close_account`` refuses a close that
    needs a category and names none."""
    try:
        uuid.UUID(ref)
    except ValueError:
        category = ensure_category_path(session, ref, actor_token_id=actor_token_id)
    else:
        category = get_account(session, uuid.UUID(ref))
    if not category.is_virtual:
        raise LedgerError(f"{category.path} is not a category (virtual account)")
    refuse_system_account(category)
    refuse_system_path(category.path)
    return category


def _lock(session: Session, account_id: uuid.UUID) -> Account:
    """The account row, locked and read fresh (``purser.locks``)."""
    account = locks.lock_account(session, account_id)
    assert account is not None  # the caller just read it
    return account


def close_account(
    session: Session,
    *,
    account_id: uuid.UUID,
    adjustment_category: str | None,
    token: ApiToken | None,
    on: date_type | None = None,
    note: str | None = None,
    closed_on: date_type | None = None,
) -> dict[str, Any]:
    """Close a REAL account (DESIGN §3.4): void its expected instances, post a
    guided balancing adjustment as an ordinary transaction, verify exact-zero,
    unmap any SimpleFIN link, then stamp ``closed_at`` (read-only thereafter).

    A hand-valued asset (decision 116) takes no category: what is left on it
    is the rest of its change in value — a gain or loss at sale, or the whole
    value when written off — posted as a value change against
    equity.revaluation, dated ``on`` (the sale date; default the ledger day)
    with ``note``, so no leftover reads as spending.

    ``closed_on`` (issue #810, decision 168) closes the account as of a past
    ledger day, the day an import's source says it was closed or a person
    gives (``POST /accounts/{id}/close`` ``as_of``, #857): ``closed_at`` is
    stamped on that day instead of now, so net worth stops counting the
    account's holdings from then, and a closing adjustment or
    value change is dated that day. It is refused in the future and before
    the account's last live transaction. ``token`` is None only for
    an operator command, which has no signed-in caller.

    Preconditions refuse the close (LedgerError -> 422) rather than papering
    over live state: no active schedules target the account, and no live
    pending transactions touch it. Corrections after close require reopen.
    """
    actor = token.id if token is not None else None
    account = get_account(session, account_id)
    if account.is_virtual:
        raise LedgerError(f"{account.path} is a category; categories are not closed")
    # Account before watermark (#403): the row is locked before the closing
    # adjustment marks the balance watermark, the order every account writer
    # (holdings, reconciliation, the importer) keeps, so none can deadlock it.
    account = _lock(session, account.id)
    if account.closed_at is not None:
        raise LedgerError(f"{account.path} is already closed")
    refuse_out_of_range(closed_on, "closed_on")
    refuse_out_of_range(on, "on")
    if closed_on is not None:
        if closed_on > clock.ledger_today():
            raise LedgerError(f"closed_on {closed_on} is in the future")
        last = session.execute(
            select(func.max(Transaction.date))
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == account.id,
                Transaction.status.in_(["pending", "posted"]),
            )
        ).scalar_one()
        if last is not None and closed_on < last:
            raise LedgerError(
                f"{account.path} has a transaction dated {last}, after closed_on {closed_on}"
            )

    # (b) Preconditions.
    active = list(
        session.execute(
            select(Schedule).where(Schedule.account_id == account.id, Schedule.status == "active")
        ).scalars()
    )
    if active:
        names = ", ".join(sorted(s.name for s in active))
        raise LedgerError(
            f"{account.path} has active schedules targeting it ({names}); "
            "pause or delete them before closing"
        )
    pending = session.execute(
        select(func.count(func.distinct(Transaction.id)))
        .select_from(Transaction)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(Posting.account_id == account.id, Transaction.status == "pending")
    ).scalar_one()
    if pending:
        raise LedgerError(
            f"{account.path} has {pending} live pending transaction(s); resolve them before closing"
        )

    # (c) Auto-void expected instances (expected -> void is a legal core
    # transition; done in-service, per-row audit in transition_status' shape).
    expected = list(
        session.execute(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == account.id,
                Transaction.status == core.Status.EXPECTED.value,
                Transaction.superseded_by.is_(None),
            )
            .distinct()
        ).scalars()
    )
    voided_ids: list[str] = []
    for tx in expected:
        tx.status = core.Status.VOID.value
        session.flush()
        audit.record(
            session,
            actor_token_id=actor,
            action="transaction.void",
            entity_type="transaction",
            entity_id=tx.id,
            before={"status": core.Status.EXPECTED.value},
            after={"status": core.Status.VOID.value, "reason": "account.close"},
        )
        voided_ids.append(str(tx.id))

    # (d) Guided balance adjustment, posted BEFORE the account goes read-only.
    balance = account_balances(session, [account.id]).get(account.id, Decimal(0))
    adjustment_tx_id: uuid.UUID | None = None
    from purser import assets as assets_service

    # An asset's or a loan's leftover is a value change against
    # equity.revaluation, never a category (decisions 116 and 190).
    if balance != 0 and account.type in assets_service.VALUE_CHANGE_TYPES:
        change = assets_service.record_value_change(
            session,
            account_ref=str(account.id),
            as_of=on or closed_on or clock.ledger_today(),
            amount=-balance,
            token=token,
            note=note
            or (
                "Closed: the rest of its balance"
                if account.type == "loan"
                else "Closed: the rest of its change in value"
            ),
            origin=core.Origin.SYSTEM,
            lock=False,
        )
        adjustment_tx_id = change.transaction.id
    elif balance != 0:
        if adjustment_category is None:
            raise LedgerError(
                f"{account.path} has a live balance of {balance}; provide "
                "adjustment_category to post a closing balance adjustment"
            )
        category = _resolve_adjustment_category(session, adjustment_category, actor_token_id=actor)
        adjustment = create_flat_transaction(
            session,
            account_ref=str(account.id),
            category_ref=str(category.id),
            amount=-balance,
            # On the day the account closes: a past day for a close as of
            # one (issue #857), so nothing is dated after the close.
            date=closed_on or clock.ledger_today(),
            description="Closing adjustment",
            requested_status=core.Status.POSTED,
            token=token,
        )
        adjustment_tx_id = adjustment.id

    # (e) Exact-zero check.
    balance = account_balances(session, [account.id]).get(account.id, Decimal(0))
    if balance != Decimal("0"):
        raise LedgerError(
            f"{account.path} still has a live balance of {balance} after adjustment; cannot close"
        )

    # (f) Unmap any SimpleFIN link (the feed account reappears as unmapped in
    # discovery — honest); mirrors feed.service.map_account's holder clearing.
    unmapped = account.connection_id is not None or account.external_id is not None
    if unmapped:
        from purser.holdings import service as holdings_service

        # A manual period still waiting for the feed ends today (decision 88).
        holdings_service.end_period_unmapped(session, account, actor_token_id=actor)
        before = {
            "external_id": account.external_id,
            "connection_id": str(account.connection_id) if account.connection_id else None,
        }
        account.external_id = None
        account.connection_id = None
        audit.record(
            session,
            actor_token_id=actor,
            action="account.unmap",
            entity_type="account",
            entity_id=account.id,
            before=before,
            after={"external_id": None, "connection_id": None, "reason": "closed"},
        )

    # (g) Close.
    if closed_on is None:
        account.closed_at = datetime.now(UTC)
    else:
        # Noon of that ledger day, and never an instant still to come (the
        # ledger's clock decided above that the day is not in the future).
        stamp = datetime.combine(closed_on, time(12), tzinfo=clock.ledger_zone())
        account.closed_at = min(stamp, clock.ledger_now()).astimezone(UTC)
    session.flush()
    # Net-worth inclusion flips at the close date (holdings are
    # suppressed from it onward); postings were zeroed via the funnel-marked
    # adjustment, so only the networth cursor needs the close date.
    balances.mark_dirty(session, clock.ledger_date(account.closed_at), networth_only=True)
    audit.record(
        session,
        actor_token_id=actor,
        action="account.close",
        entity_type="account",
        entity_id=account.id,
        after={
            "closed_at": account.closed_at.isoformat(),
            "adjustment_tx_id": str(adjustment_tx_id) if adjustment_tx_id else None,
            "voided_expected_ids": voided_ids,
            "unmapped": unmapped,
        },
    )
    events.emit(
        session,
        type_="account.closed",
        entity_type="account",
        entity_id=account.id,
        payload={"path": account.path, "closed_at": account.closed_at.isoformat()},
    )
    return {"closed_at": account.closed_at, "adjustment_tx_id": adjustment_tx_id}


def reopen_account(session: Session, *, account_id: uuid.UUID, token: ApiToken) -> Account:
    """Clear ``closed_at`` so the account accepts writes again (DESIGN §3.4)."""
    account = get_account(session, account_id)
    if account.is_virtual:
        raise LedgerError(f"{account.path} is a category; categories are not closed")
    if account.closed_at is None:
        raise LedgerError(f"{account.path} is not closed")
    before = {"closed_at": account.closed_at.isoformat()}
    reopened_from = clock.ledger_date(account.closed_at)
    account.closed_at = None
    session.flush()
    # Holdings re-enter net worth from the old close date onward.
    balances.mark_dirty(session, reopened_from, networth_only=True)
    audit.record(
        session,
        actor_token_id=token.id,
        action="account.reopen",
        entity_type="account",
        entity_id=account.id,
        before=before,
        after={"closed_at": None},
    )
    events.emit(
        session,
        type_="account.reopened",
        entity_type="account",
        entity_id=account.id,
        payload={"path": account.path},
    )
    return account
