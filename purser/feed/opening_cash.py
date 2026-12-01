"""Opening cash: a feed-holdings brokerage account's cash before its first row
(issue #688 slice 2, DESIGN §7.7; extends decision 123 to these accounts).

A Plaid brokerage account linked for holdings carries no rows: its cash is
the true-ups' (decision 119) adjustments, which keep it at the broker's
balance less its holdings. When its investment transactions arrive (up to 24
months, often late and in pieces), the rows say what that cash was, so:

- the true-ups made so far are reversed to zero (the correction pair: a
  posted row is never edited), and
- one system entry, against ``equity.opening_balances``, stands for the cash
  before the first row: the broker's cash on day ``B`` (``target_cash``: the
  balance less the holdings, which must agree with Plaid's reported cash, the
  true-up's own test) less every row dated on or before ``B``.

``amount = target_cash - sum(rows dated on or before B)``. With the broker
anchor it is re-derived after every import, void, restore, purge and replay
(``reseat``, run beside the starting balance's), and replaced through the
correction pair when it changes. Its consequence is exact, whatever order rows arrive in: on every
day from ``B`` on, the account's cash is ``target_cash`` plus the rows dated
after ``B``, so history arriving never moves today's balance, and the entry
plus the rows dated on or before ``B`` is always the cash it was derived
from. The rows counted are every live chain head on the account except the
entry's own chain and a true-up still standing (Purser's own adjustments,
which follow the broker on later days); a person's correction of a true-up is
a row like any other.

The entry is dated the day before the earliest row (never after ``B``), so
the cash read on a past day is the history's, not a step.

Two anchors (recorded on the row). ``broker``: set from a fetch the true-up
would trust (``trueup.target_cash``) on an account the true-up keeps in step;
re-derived as above whenever a row dated on or before B arrives or goes,
since the broker's figure on B already counts every such row. ``ledger``:
when no figure is trusted and the true-up is off, Purser's own cash on B (the
ledger day of the landing fetch) before the rows landed; computed ONCE, at
landing, after the archive import, and never re-derived: Purser's cash on B
did not count rows that had not arrived, so a late row, a void or a restore
moves the balance as on any plain account. A purge takes rows out and the
replay puts them back; between the two the balance is short by the purged
rows.

Anything else **fails closed**: with the true-up on and no trusted figure, the
account's cash rows wait (none imported, the reason reported with the sync and
on the account's feed status) until a fetch can set it; its share movements
are recorded regardless. An account whose holdings are entered in Purser takes
its cash rows from its ``feed_start`` on, with no opening cash.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, aliased

from purser import audit, clock, events, ledger
from purser.core import ledger as core
from purser.feed import trueup
from purser.models import (
    Account,
    BrokerageOpeningCash,
    BrokerageTrueUp,
    Posting,
    RawFetch,
    Transaction,
)

log = structlog.get_logger()

PAYEE = "Opening cash"
DESCRIPTION = "Cash before the first transaction, from the broker's balance less its holdings"
REVERSED_DESCRIPTION = "Balance adjustment taken back: the account's transactions arrived"

# What an import does with one account's investment transactions.
PLAIN = "plain"  # imported as rows, no opening cash (hand-tracked, switch off)
LAND = "land"  # imported, then the true-ups reversed and the opening cash set
LANDED = "landed"  # imported; the opening cash already exists and follows
WAIT = "wait"  # none imported: no figure to set the opening cash from

# Why a reseat or a set wrote the entry.
HISTORY_ARRIVED = "history_arrived"
ROWS_CHANGED = "rows_changed"


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str | None = None
    target: trueup.Target | None = None
    ledger_anchor: "LedgerAnchor | None" = None
    facts: dict[str, str] = field(default_factory=dict)


def _q(value: Decimal) -> Decimal:
    quantized = core.quantize(value)
    return quantized if quantized != 0 else core.quantize(Decimal(0))


def get(session: Session, account_id: uuid.UUID) -> BrokerageOpeningCash | None:
    return session.get(BrokerageOpeningCash, account_id)


# Why an account's cash rows wait that only the institution can change: a
# standing note on the account (Connections, ``feed_status``), never a Needs
# attention item that could not clear. Every other reason a person can act on
# (or that clears by itself at a later sync).
STANDING_REASONS = frozenset({trueup.UNVESTED_HOLDINGS, "currency"})
# The reasons that are a Needs attention item: a person can act on them.
ATTENTION_REASONS = frozenset({trueup.CASH_MISMATCH, "reconciled", "unpriced_holdings"})
# A standing true-up is held by another writer: the landing waits for the
# next sync (it never waits for a row while the import holds the watermark).
BUSY = "busy"

BROKER = "broker"
LEDGER = "ledger"


@dataclass(frozen=True)
class LedgerAnchor:
    """Purser's own cash on ``balance_date`` before the rows land: the anchor
    when no broker figure is trusted (the true-up is off)."""

    balance_date: date
    cash: Decimal


def decide(
    session: Session,
    *,
    account: Account,
    sf_account: dict[str, Any],
    raw_fetch: RawFetch,
    stale_days: int,
) -> Decision:
    """What the import does with this account's cash rows from this fetch,
    asked before any of them is imported. The holdings set for the fetch's
    date is stored before this is asked.

    A landing takes the account's standing true-up rows without waiting
    (``skip_locked``): the import may already hold the balance watermark, and
    a person recategorizing a true-up takes the row first and the watermark
    after. A busy row makes the rows wait for the next sync (``busy``), which
    lands them all from the archive (LOCK ORDER, ``purser.matching``)."""
    if get(session, account.id) is not None:
        # Set once; it follows every row that arrives from now on, whatever
        # the account's switches say later (``reseat``).
        return Decision(LANDED)
    if account.holdings_source != "feed":
        return Decision(PLAIN, "manual_holdings")
    if account.type != "brokerage":
        return Decision(PLAIN, "not_brokerage")
    if account.reconciled_through is not None:
        # A person's statement about the balance on a past day: the history
        # would reshape every balance before B. Never moved silently.
        return Decision(WAIT, "reconciled")
    if account.currency.strip() != ledger.securities_account(session).currency.strip():
        return Decision(WAIT, "currency")
    if not account.balance_true_up:
        # No broker figure is trusted: the rows land on Purser's own cash as
        # it stands, so the balance from that day on does not move (D3).
        anchor = _ledger_anchor(session, account, sf_account, raw_fetch)
        if not _standing_true_ups_free(session, account):
            return Decision(WAIT, BUSY)
        return Decision(LAND, ledger_anchor=anchor)
    found = trueup.target_cash(
        session, account=account, sf_account=sf_account, raw_fetch=raw_fetch, stale_days=stale_days
    )
    if isinstance(found, trueup.Outcome):
        facts = {k: str(v) for k, v in (found.detail or {}).items()}
        return Decision(WAIT, found.status, facts=facts)
    if not _standing_true_ups_free(session, account):
        return Decision(WAIT, BUSY)
    return Decision(LAND, target=found)


def _ledger_anchor(
    session: Session, account: Account, sf_account: dict[str, Any], raw_fetch: RawFetch
) -> LedgerAnchor:
    """The day B the ledger anchor holds, the ledger day of the fetch that
    lands the rows (never a later day: a posting dated after it, a hand entry
    dated ahead included, is simply not part of the anchored cash), and
    Purser's cash that day, pending included, before any row lands."""
    from purser import clock, reconciliation

    on = clock.ledger_date(raw_fetch.fetched_at)
    cash = reconciliation.ledger_balance(
        session, account.id, on, reconciliation.BASIS_PENDING_INCLUSIVE
    )
    return LedgerAnchor(balance_date=on, cash=_q(Decimal(cash)))


def _standing(session: Session, account: Account) -> list[Transaction]:
    """The account's true-ups still standing (their own chain heads)."""
    reversal = aliased(Transaction)
    return list(
        session.execute(
            select(Transaction)
            .join(BrokerageTrueUp, BrokerageTrueUp.transaction_id == Transaction.id)
            .where(
                BrokerageTrueUp.account_id == account.id,
                Transaction.status == core.Status.POSTED.value,
                ~exists().where(reversal.reverses_id == Transaction.id),
            )
            .order_by(Transaction.date, Transaction.created_at, Transaction.id)
        ).scalars()
    )


def _standing_true_ups_free(session: Session, account: Account) -> bool:
    """Lock the standing true-ups now, without waiting; False when another
    writer holds one (the landing then waits for the next sync)."""
    rows = _standing(session, account)
    if not rows:
        return True
    try:
        ledger.lock_rows(session, rows, skip_locked=True)
    except ledger.RowBusy:
        return False
    return True


def _live_true_ups() -> Any:
    return select(BrokerageTrueUp.transaction_id)


def _counted_rows(account_id: uuid.UUID) -> Any:
    """The account's live chain heads the entry gives way to: pending or
    posted, not reversed, not the entry's own chain (``equity.opening_balances``
    legs Purser wrote), not a standing true-up."""
    from purser.starting_balance import _own_rows

    reversal = aliased(Transaction)
    return (
        select(Posting.amount, Transaction.date, Transaction.id)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(
            Posting.account_id == account_id,
            Transaction.status.in_(["pending", "posted"]),
            ~exists().where(reversal.reverses_id == Transaction.id),
            Transaction.id.not_in(_own_rows()),
            Transaction.id.not_in(_live_true_ups()),
        )
    )


def _derive(session: Session, row: BrokerageOpeningCash) -> tuple[Decimal, date]:
    """The entry's amount and date as the rows stand now."""
    counted = _counted_rows(row.account_id).subquery()
    through, earliest = session.execute(
        select(
            func.coalesce(func.sum(counted.c.amount).filter(counted.c.date <= row.balance_date), 0),
            func.min(counted.c.date).filter(counted.c.amount != 0),
        )
    ).one()
    amount = _q(Decimal(row.target_cash) - Decimal(through))
    on = row.balance_date
    if earliest is not None:
        # The day before the earliest row, clamped: a row dated the first
        # day Python represents (stored before the ledger's dates were
        # bounded) must not stop the import with an overflow.
        on = min(on, core.days_before(earliest))
    return amount, on


def _write(
    session: Session,
    account: Account,
    row: BrokerageOpeningCash,
    *,
    amount: Decimal,
    on: date,
    reason: str,
    extra: dict[str, Any] | None = None,
) -> Transaction | None:
    """Make the entry say ``amount`` on ``on``: post it when there is none,
    replace it through the correction pair otherwise."""
    previous = _q(Decimal(row.amount))
    opening = ledger.opening_balances_account(session)
    currency = account.currency.strip()
    tx: Transaction | None
    if row.transaction_id is None:
        tx = (
            None
            if amount == 0
            else ledger.create_flat_transaction(
                session,
                account_ref=str(account.id),
                category_ref=str(opening.id),
                amount=amount,
                date=on,
                payee_name=PAYEE,
                description=DESCRIPTION,
                requested_status=core.Status.POSTED,
                origin=core.Origin.SYSTEM,
                token=None,
                system_leg=True,
            )
        )
    else:
        head = ledger.lock_transaction(session, row.transaction_id)
        tx = ledger.reverse_and_replace_with_specs(
            session,
            tx=head,
            token=None,
            replacement_specs=[
                core.PostingSpec(account_id=account.id, amount=amount, currency=currency),
                core.PostingSpec(account_id=opening.id, amount=_q(-amount), currency=currency),
            ],
            date=on,
            payee_name=PAYEE,
            description=DESCRIPTION,
            origin=core.Origin.SYSTEM,
            action="account.opening_cash_replace",
            audit_extra={"account_id": str(account.id), "reason": reason},
        )
    row.transaction_id = tx.id if tx is not None else None
    row.amount = amount
    row.updated_at = clock._utc_now()
    session.flush()
    facts = {
        "account_id": str(account.id),
        "reason": reason,
        "amount": str(amount),
        "previous_amount": str(previous),
        "date": on.isoformat(),
        "balance_date": row.balance_date.isoformat(),
        "anchor": row.anchor,
        "target_cash": str(_q(Decimal(row.target_cash))),
        "reported": str(_q(Decimal(row.reported))) if row.reported is not None else None,
        "holdings_value": str(_q(Decimal(row.holdings_value)))
        if row.holdings_value is not None
        else None,
        "raw_fetch_id": str(row.raw_fetch_id),
        "transaction_id": str(tx.id) if tx is not None else None,
        **(extra or {}),
    }
    audit.record(
        session,
        actor_token_id=None,
        action="account.opening_cash",
        entity_type="account",
        entity_id=account.id,
        before={"amount": str(previous)},
        after=facts,
    )
    # The event carries the entry's amounts (withheld as single amounts) and
    # the broker's balance and holdings (aggregates), never the derived
    # target cash (which is their difference): the audit row keeps it.
    events.emit(
        session,
        type_="account.opening_cash_set",
        entity_type="account",
        entity_id=account.id,
        payload={
            "path": account.path,
            "currency": currency,
            **{k: v for k, v in facts.items() if k != "target_cash"},
        },
    )
    return tx


def _reverse_true_ups(session: Session, account: Account) -> list[str]:
    """Every standing true-up of the account reversed to zero (the
    correction pair), oldest first: the rows that arrived say what that cash
    was. A true-up a person recategorized is theirs and stays."""
    securities = ledger.securities_account(session)
    currency = account.currency.strip()
    standing = _standing(session, account)
    reversed_ids: list[str] = []
    for tx in standing:
        ledger.reverse_and_replace_with_specs(
            session,
            tx=tx,
            token=None,
            replacement_specs=[
                core.PostingSpec(account_id=account.id, amount=_q(Decimal(0)), currency=currency),
                core.PostingSpec(
                    account_id=securities.id, amount=_q(Decimal(0)), currency=currency
                ),
            ],
            description=REVERSED_DESCRIPTION,
            origin=core.Origin.SYSTEM,
            action="account.balance_true_up_reverse",
            audit_extra={"account_id": str(account.id), "reason": HISTORY_ARRIVED},
        )
        reversed_ids.append(str(tx.id))
    return reversed_ids


def land(
    session: Session, *, account: Account, decision: Decision, raw_fetch: RawFetch
) -> dict[str, Any]:
    """History arrived on an account that had none (its rows, archived ones
    included, are already imported in the same transaction): reverse its
    standing true-ups and set its opening cash, anchored on the broker's
    trusted figure (``broker``) or on Purser's own cash before the rows
    landed (``ledger``). Either way, from ``B`` on the balance is the
    anchor's: with a trusted figure that is the broker's cash, which the
    true-up would have set; without one it is what the account already
    read, so nothing from ``B`` on moves. The caller holds the account's
    lock (and ``decide`` the true-ups')."""
    reversed_ids = _reverse_true_ups(session, account)
    if decision.target is not None:
        target = decision.target
        row = BrokerageOpeningCash(
            account_id=account.id,
            transaction_id=None,
            raw_fetch_id=raw_fetch.id,
            anchor=BROKER,
            balance_date=target.balance_date,
            reported=target.reported,
            holdings_value=target.holdings_value,
            target_cash=target.cash,
            amount=_q(Decimal(0)),
        )
    else:
        anchor = decision.ledger_anchor
        assert anchor is not None
        row = BrokerageOpeningCash(
            account_id=account.id,
            transaction_id=None,
            raw_fetch_id=raw_fetch.id,
            anchor=LEDGER,
            balance_date=anchor.balance_date,
            reported=None,
            holdings_value=None,
            target_cash=anchor.cash,
            amount=_q(Decimal(0)),
        )
    session.add(row)
    session.flush()
    amount, on = _derive(session, row)
    tx = _write(
        session,
        account,
        row,
        amount=amount,
        on=on,
        reason=HISTORY_ARRIVED,
        extra={"true_ups_reversed": reversed_ids},
    )
    return {
        "account_id": str(account.id),
        "anchor": row.anchor,
        "amount": str(amount),
        "date": (tx.date if tx is not None else on).isoformat(),
        "balance_date": row.balance_date.isoformat(),
        "true_ups_reversed": len(reversed_ids),
    }


def reseat(
    session: Session, account_id: uuid.UUID, *, skip_locked: bool = True
) -> dict[str, Any] | None:
    """Re-derive one account's opening cash and replace the entry when its
    amount or date changed. None when the account has none, is closed, is
    held by another writer (the next pass has it), or nothing changed."""
    if get(session, account_id) is None:
        return None
    account = session.execute(
        select(Account)
        .where(Account.id == account_id)
        .with_for_update(key_share=True, skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if account is None or account.closed_at is not None:
        return None
    row = session.execute(
        select(BrokerageOpeningCash)
        .where(BrokerageOpeningCash.account_id == account_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None or row.anchor == LEDGER:
        # A ledger anchor is computed once, at landing: Purser's own cash on
        # B did not include rows that had not arrived, so a late row, a void
        # or a restore moves the balance as on any account (decision 183).
        return None
    amount, on = _derive(session, row)
    tx = session.get(Transaction, row.transaction_id) if row.transaction_id else None
    if amount == _q(Decimal(row.amount)) and (tx is None or tx.date == on):
        return None
    affected = moves_reconciled_day(
        account,
        old_amount=_q(Decimal(row.amount)),
        old_date=tx.date if tx else None,
        new_amount=amount,
        new_date=on,
    )
    written = _write(
        session,
        account,
        row,
        amount=amount,
        on=on,
        reason=ROWS_CHANGED,
        extra={"reconciliation_affected": True} if affected else None,
    )
    return {
        "account_id": str(account.id),
        "kind": "opening_cash",
        "status": "set",
        "amount": str(amount),
        "entry_date": written.date.isoformat() if written is not None else None,
        "transaction_id": str(written.id) if written is not None else None,
        **({"reconciliation_affected": True} if affected else {}),
    }


def moves_reconciled_day(
    account: Account,
    *,
    old_amount: Decimal,
    old_date: date | None,
    new_amount: Decimal,
    new_date: date,
) -> bool:
    """Whether replacing the entry (``old`` by ``new``) moves the account's
    balance on its reconciled-through day: the reconciliation recorded there
    then reads stale (decision 61), which the reseat's audit row, event and
    the sync result say, as a void's ``reconciliation_affected`` does."""
    through = account.reconciled_through
    if through is None:
        return False
    before = old_amount if old_date is not None and old_date <= through else Decimal(0)
    after = new_amount if new_date <= through else Decimal(0)
    return before != after


def account_ids(session: Session, *, connection_id: uuid.UUID | None = None) -> list[uuid.UUID]:
    query = select(BrokerageOpeningCash.account_id)
    if connection_id is not None:
        query = query.join(Account, Account.id == BrokerageOpeningCash.account_id).where(
            Account.connection_id == connection_id
        )
    return list(session.execute(query.order_by(BrokerageOpeningCash.account_id)).scalars())


def entry_ids(session: Session, tx_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Which of ``tx_ids`` are an opening cash as it stands now."""
    if not tx_ids:
        return set()
    found = session.execute(
        select(BrokerageOpeningCash.transaction_id).where(
            BrokerageOpeningCash.transaction_id.in_(tx_ids)
        )
    ).scalars()
    return {tx_id for tx_id in found if tx_id is not None}


def absorbs(session: Session, account_id: uuid.UUID, on: date) -> date | None:
    """The opening cash entry's date when the account's opening cash takes
    back (absorbs) a change of a row dated ``on``: the row is on or before
    its day B. None when it has none, or the row is after B."""
    row = get(session, account_id)
    if row is None or row.anchor != BROKER or on > row.balance_date:
        return None
    tx = session.get(Transaction, row.transaction_id) if row.transaction_id else None
    if tx is None:
        # No entry posted yet (zero): the re-derivation posts it before the
        # earliest row, never after this one.
        return core.days_before(min(on, row.balance_date))
    return min(tx.date, core.days_before(on))


def follow(session: Session, txs: Any) -> list[dict[str, Any]]:
    """Re-derive the opening cash of every account ``txs`` post to that has
    one, right after a write that moved rows there without an import (a
    split's backing attached or detached, a split made or undone, #627): the
    rows it absorbs changed, and nothing else reseats before the sync's
    true-up reads the postings. Never waits for an account another writer
    holds (the writer may hold the balance watermark already): that one is
    reseated by the next pass (the sync's ``reseat_all``)."""
    ids: set[uuid.UUID] = set()
    for tx in txs:
        if tx is None:
            continue
        for posting in tx.postings:
            ids.add(posting.account_id)
    if not ids:
        return []
    with_opening = session.execute(
        select(BrokerageOpeningCash.account_id).where(BrokerageOpeningCash.account_id.in_(ids))
    ).scalars()
    out = []
    for account_id in sorted(with_opening):
        moved = reseat(session, account_id, skip_locked=True)
        if moved is not None:
            out.append(moved)
    return out


def splits_across(
    session: Session, split: Transaction, row: Transaction, *, account_id: uuid.UUID | None = None
) -> bool:
    """Whether ``row`` (on an account with an opening cash) would back a
    split line across that opening cash's day B: the split dated on or
    before B (the opening cash counts its line), the row after it. Such a
    row never backs the line (#627 with #688 slice 2): attaching it would
    take cash that is really there out of the balance from B on."""
    if account_id is None:
        real = [p for p in row.postings if p.account is not None and not p.account.is_virtual]
        if len(real) != 1:
            return False
        account_id = real[0].account_id
    opening = get(session, account_id)
    return (
        opening is not None
        and opening.anchor == BROKER
        and split.date <= opening.balance_date < row.date
    )
