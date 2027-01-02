"""Account reconciliation: one entry to the bank's figure (issue #268, DESIGN
§3.7, decisions 61 and 215).

An owner states "the statement balance of account A on date D was X". Purser
compares X with its own balance of A on D, posts ONE entry dated D for the
difference (none when they already agree), and records the reconciliation.
That is all a reconciliation is (decision 215):

- **Any date, any number of times, in any order.** The same date again posts
  whatever difference remains, so a repeat of the same figure posts nothing.
  An entry dated D moves every later day, so reconciling an earlier date after
  a later one moves the later one by the difference: reconcile oldest first.
- **Nothing is re-checked or refused afterwards.** A later backdated change is
  the register's, not the reconciliation's. To take a reconciliation back the
  person voids its entry (a property's or a loan's value change is reversed
  instead); reconciling again posts the remaining difference.
- **Recorded either way.** A clean reconcile (difference 0) is recorded too:
  adjustment 0, no transaction. "Last reconciled" (:func:`last_reconciled`) is
  the newest date among the records that still stand; it is information only.
- **Two bases.** Banks report a posted-only or a pending-inclusive balance
  (§7.3), so every record names the one it was compared on.
- **Or a list of what the figure includes.** With ``included_ids`` (decision
  457) the figure is compared with the account's cleared balance plus the
  not cleared transactions the caller names, posted or pending. Committing
  marks those cleared, except one the bank lists as pending, and leaves the
  rest of the list waiting.
- **Statement convention in, ledger sign inside.** Callers pass the figure the
  statement shows (positive = money held, or for a liability the amount owed);
  Purser converts it. Every amount it returns, except the echoed
  ``statement_balance``, is in ledger sign.
- **Dry run is the commit path.** :func:`reconcile` computes the outcome first
  and writes only when ``dry_run`` is false.
- **Serialized per account.** A commit locks the account row before anything
  is read, so two reconciles of one account never read the same register, and
  then the balance watermark, so no other write lands between its reads. A
  dry run takes no lock; its caller reads one snapshot (``consistent_read``).
"""

import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

from sqlalchemy import select, text
from sqlalchemy.orm import Session, selectinload

from purser import (
    audit,
    balances,
    clearing,
    clock,
    events,
    hand_entries,
    ledger,
    locks,
)
from purser import transaction_identity as identity
from purser.admin import security
from purser.assets import VALUE_CHANGE_TYPES
from purser.core import ledger as core
from purser.db import id_in
from purser.feed.drift import ELIGIBLE_TYPES as _DRIFT_TYPES
from purser.ledger.errors import refuse_out_of_range
from purser.models import Account, AccountReconciliation, ApiToken, Transaction

BASIS_POSTED = "posted"
BASIS_PENDING_INCLUSIVE = "pending_inclusive"
BASES = (BASIS_POSTED, BASIS_PENDING_INCLUSIVE)

# Ordinary postings-balance accounts. Manual brokerage requires explicit
# cash-only intent: its overall balance also includes holdings (§8).
# Hand-valued assets (property) and loans reconcile too (decisions 113 and
# 190): "worth X on D", "owed X on D", with the difference posted against
# equity.revaluation instead of the adjustments category.
ELIGIBLE_TYPES = _DRIFT_TYPES
ASSET_PAYEE = "Asset value"
LOAN_PAYEE = "Loan balance"

# A liability's statement shows the amount OWED as a positive number, while
# its ledger balance is negative when owed (§7.3 — SimpleFIN uses the ledger's
# convention). Statement figures for these types are negated on the way in.
LIABILITY_TYPES = frozenset({"credit_card", "loan"})

# The one place adjustments land, so "how much did reconciling plug this
# year" is a category rollup. Auto-created on first use.
CATEGORY_PATH = ledger.BALANCE_ADJUSTMENTS_PATH
CATEGORY_NAME = "Reconciliation Adjustments"
CATEGORY_DESCRIPTION = (
    "System category: the balancing entry Purser posts when an account is "
    "reconciled to a statement balance. Never use it for an ordinary transaction."
)
PAYEE = "Balance reconciliation"

_MAX_ABS = Decimal("1e16")  # NUMERIC(20,4)

# The ledger balance of an account at the end of a date, in both bases, for a
# batch of (account, date) points in ONE statement — the single computation
# behind the reconcile and its dry run (and the importer's, the true-up's and
# the starting balance's reads). Live sums over chain heads (no row reverses
# them), which is the stored running balance's own definition (§3.5)
# restricted by status; live rather than stored because the store is
# recomputed only at commit.
_BALANCES = text(
    """
WITH req AS (
    SELECT DISTINCT r.account_id, r.as_of
    FROM unnest(CAST(:accounts AS uuid[]), CAST(:dates AS date[])) AS r(account_id, as_of)
), daily AS (
    SELECT p.account_id, t.date,
           SUM(p.amount) FILTER (WHERE t.status = 'posted') AS posted,
           SUM(p.amount) AS pending_inclusive
    FROM postings p
    JOIN transactions t ON t.id = p.transaction_id
    WHERE p.account_id IN (SELECT account_id FROM req)
      AND t.status IN ('pending', 'posted')
      AND NOT EXISTS (SELECT 1 FROM transactions x WHERE x.reverses_id = t.id)
    GROUP BY p.account_id, t.date
)
SELECT q.account_id, q.as_of,
       COALESCE(SUM(d.posted), 0) AS posted,
       COALESCE(SUM(d.pending_inclusive), 0) AS pending_inclusive
FROM req q
LEFT JOIN daily d ON d.account_id = q.account_id AND d.date <= q.as_of
GROUP BY q.account_id, q.as_of
"""
)


@dataclass(frozen=True)
class Outcome:
    """What a reconcile did — or, on a dry run, would do."""

    account_id: uuid.UUID
    component: Literal["balance", "cash"]
    as_of: date
    basis: str
    statement_balance: Decimal  # as the statement shows it
    target_balance: Decimal  # ledger sign
    # The balance on as_of the figure is compared with, before the adjustment:
    # the one in basis, or with a list the cleared balance and the listed items.
    ledger_balance: Decimal
    adjustment: Decimal  # target - ledger_balance; 0 = already in balance
    category_path: str | None  # where the adjustment posts; None when 0
    balance_today: Decimal  # the same balance today, with the adjustment
    last_reconciled_on: date  # the account's "last reconciled" once this commits
    reconciliation_id: uuid.UUID | None  # None on a dry run
    adjustment_tx_id: uuid.UUID | None
    dry_run: bool
    # The rows the reconcile marks cleared (decisions 393 and 457), by stable id.
    cleared: tuple[uuid.UUID, ...] = ()
    # With a list only (None without one).
    included: "Included | None" = None


@dataclass(frozen=True)
class Included:
    """The not cleared transactions the caller says the figure includes."""

    cleared_balance: Decimal  # the account's cleared balance on as_of, before them
    items: tuple[clearing.OpenItem, ...]

    @property
    def total(self) -> Decimal:
        return _q(sum((item.amount for item in self.items), Decimal(0)))

    @property
    def to_mark(self) -> tuple[clearing.OpenItem, ...]:
        """Not one the bank lists as pending: it posts, and clears, on its own."""
        return tuple(item for item in self.items if not item.pending_at_bank)


def _q(value: Decimal) -> Decimal:
    """NUMERIC(20,4) form, with negative zero folded to zero."""
    quantized = core.quantize(value)
    return quantized if quantized != 0 else core.quantize(Decimal(0))


def to_ledger_sign(account_type: str, statement_balance: Decimal) -> Decimal:
    """A statement figure in the ledger's sign convention."""
    return _q(-statement_balance if account_type in LIABILITY_TYPES else statement_balance)


def to_statement_sign(account_type: str, ledger_balance: Decimal) -> Decimal:
    """A ledger balance as a statement would print it (the inverse)."""
    return to_ledger_sign(account_type, ledger_balance)


def ledger_balances(
    session: Session, points: Iterable[tuple[uuid.UUID, date]]
) -> dict[tuple[uuid.UUID, date], dict[str, Decimal]]:
    """``{(account, date): {"posted": x, "pending_inclusive": y}}`` at the end
    of each date. Heads-only, so it agrees with the register's stored running
    balance on the pending-inclusive basis."""
    wanted = list(dict.fromkeys(points))
    if not wanted:
        return {}
    rows = session.execute(
        _BALANCES,
        {
            "accounts": [str(account_id) for account_id, _ in wanted],
            "dates": [as_of for _, as_of in wanted],
        },
    )
    return {
        (account_id, as_of): {
            BASIS_POSTED: _q(Decimal(posted)),
            BASIS_PENDING_INCLUSIVE: _q(Decimal(pending)),
        }
        for account_id, as_of, posted, pending in rows
    }


def ledger_balance(session: Session, account_id: uuid.UUID, as_of: date, basis: str) -> Decimal:
    return ledger_balances(session, [(account_id, as_of)])[(account_id, as_of)][basis]


# Whether a record still stands: it posted nothing, or its adjustment's
# correction chain still moves the account. A void (decision 174) and an
# asset's or loan's reversed value change both end the chain in a zero row, so
# the chain nets to nothing; a restore puts the amount back, a recategorize
# keeps it. The chain is walked forward along ``reverses_id`` (the original,
# then each reversal and replacement), and its postings on the account summed.
_LAST_RECONCILED = text(
    """
WITH RECURSIVE chain AS (
    SELECT r.id AS rec, r.account_id, r.adjustment_tx_id AS tx
    FROM account_reconciliations r
    WHERE r.account_id = ANY(CAST(:accounts AS uuid[])) AND r.adjustment_tx_id IS NOT NULL
    UNION ALL
    SELECT c.rec, c.account_id, t.id
    FROM chain c JOIN transactions t ON t.reverses_id = c.tx
), net AS (
    SELECT c.rec, COALESCE(SUM(p.amount), 0) AS amount
    FROM chain c
    LEFT JOIN postings p ON p.transaction_id = c.tx AND p.account_id = c.account_id
    GROUP BY c.rec
)
SELECT r.account_id, MAX(r.as_of)
FROM account_reconciliations r
LEFT JOIN net n ON n.rec = r.id
WHERE r.account_id = ANY(CAST(:accounts AS uuid[]))
  AND (r.adjustment_tx_id IS NULL OR n.amount <> 0)
GROUP BY r.account_id
"""
)


def last_reconciled(session: Session, account_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, date]:
    """``{account: last reconciled date}`` for the accounts that have one
    (decision 215): the newest date among the account's reconciliations that
    still stand. A reconciliation whose adjustment was voided (or, on a
    property or a loan, whose value change was reversed) no longer stands, so
    undoing a mistaken one moves the date back; one that posted nothing
    always stands. Information only: nothing is refused or re-checked by it."""
    ids = list(dict.fromkeys(account_ids))
    if not ids:
        return {}
    rows = session.execute(_LAST_RECONCILED, {"accounts": [str(i) for i in ids]})
    return {account_id: as_of for account_id, as_of in rows}


def _validated_amount(value: Decimal) -> Decimal:
    try:
        if not value.is_finite() or abs(value) >= _MAX_ABS:
            raise ledger.LedgerError("statement_balance is out of range")
        if value != value.quantize(core.QUANT):
            raise ledger.LedgerError("statement_balance has more than 4 decimal places")
    except InvalidOperation as exc:
        raise ledger.LedgerError("statement_balance is out of range") from exc
    return value


def _account(session: Session, account_id: uuid.UUID, component: str, *, lock: bool) -> Account:
    """The account, refused when it does not reconcile. ``lock`` serializes
    every commit of one account on its row lock: a waiter reads the register
    only after the previous holder's entry committed.

    FOR NO KEY UPDATE, not FOR UPDATE: two reconciles still exclude each
    other, but an import inserting postings on the account (whose FK check
    takes KEY SHARE on this row) is not blocked — with FOR UPDATE, a sync
    holding the balance watermark and waiting on this row, while this
    reconcile waits on the watermark to post its adjustment, deadlocks."""
    account = locks.lock_account(session, account_id) if lock else session.get(Account, account_id)
    if account is None:
        raise ledger.NotFoundError(f"account {account_id} not found")
    if account.is_virtual:
        raise ledger.LedgerError(f"{account.path} is a category; only real accounts reconcile")
    if account.type == "brokerage":
        if component != "cash":
            raise ledger.LedgerError(
                "brokerage reconciliation requires component='cash' and the statement's "
                "cash balance, never its total account value"
            )
        if account.holdings_source != "manual":
            raise ledger.LedgerError("brokerage cash reconciliation requires manual holdings")
    elif component != "balance":
        raise ledger.LedgerError("component='cash' is only for manual brokerage accounts")
    elif account.type not in ELIGIBLE_TYPES | VALUE_CHANGE_TYPES:
        raise ledger.LedgerError(
            f"{account.path} is a {account.type} account; reconciliation compares a "
            f"postings balance ({', '.join(sorted(ELIGIBLE_TYPES | VALUE_CHANGE_TYPES))})."
        )
    return account


def adjustment_path(account_type: str) -> str:
    """Where a reconciliation's difference posts: an asset's or a loan's
    against equity.revaluation (a change in its value or balance), anything
    else's to the reconciliation-adjustments category (a plug)."""
    return ledger.REVALUATION_PATH if account_type in VALUE_CHANGE_TYPES else CATEGORY_PATH


def _cleared_in(figures: dict[str, Decimal], items: Iterable[clearing.OpenItem]) -> Decimal:
    """The cleared balance: what is left of the balance without the items of
    the Not cleared list that count in it."""
    return figures[BASIS_PENDING_INCLUSIVE] - sum(
        (item.amount for item in items if item.counted), Decimal(0)
    )


def _included(
    session: Session,
    account: Account,
    as_of: date,
    ids: Collection[uuid.UUID],
    open_: dict[uuid.UUID, clearing.OpenItem],
    figures: dict[str, Decimal],
    today: date,
) -> Included:
    """The items ``ids`` name among ``open_``, the account's not cleared
    transactions. Raises for one that is not there: in the words a single mark
    is refused with when it cannot be marked at all, and naming it."""
    named = identity.resolve_many(session, ids)
    unlisted = [given for given in ids if named.get(given) not in open_]
    for given in unlisted:
        row = session.get(Transaction, named[given]) if given in named else None
        if row is not None and any(p.account_id == account.id for p in row.postings):
            try:
                clearing.refuse_unmarkable(session, row, account, today)
            except ledger.LedgerError as exc:
                raise ledger.LedgerError(f"transaction {given}: {exc}") from exc
    if unlisted:
        raise ledger.LedgerError(
            f"{account.path} does not list these as not cleared on or before {as_of}: "
            f"{', '.join(str(given) for given in unlisted)}"
        )
    chosen = {named[given] for given in ids}
    return Included(
        cleared_balance=_q(_cleared_in(figures, open_.values())),
        items=tuple(item for row_id, item in open_.items() if row_id in chosen),
    )


def _posted_with_marks(
    session: Session, account: Account, figures: dict[str, Decimal], through: date, today: date
) -> Decimal:
    """The posted balance plus the pending rows a person marked cleared: the
    bank's posted balance has their money (DESIGN §5.21)."""
    return figures[BASIS_POSTED] + sum(
        (
            clearing.amount_on(row, account.id)
            for row in clearing.marked_pending(session, account.id, today)
            if row.date <= through
        ),
        Decimal(0),
    )


def _refuse_future(as_of: date, today: date) -> None:
    if as_of > today:
        raise ledger.LedgerError(
            f"as_of {as_of} is in the future; reconcile a statement date on or before {today}"
        )


def reconcile(
    session: Session,
    *,
    account_id: uuid.UUID,
    as_of: date,
    statement_balance: Decimal,
    token: ApiToken,
    basis: str = BASIS_POSTED,
    component: Literal["balance", "cash"] = "balance",
    included_ids: Collection[uuid.UUID] | None = None,
    dry_run: bool = False,
    today: date | None = None,
    note: str | None = None,
) -> Outcome:
    """Reconcile ``account_id`` to ``statement_balance`` (statement convention)
    at the end of ``as_of`` in ``basis`` (decision 215): post one entry dated
    ``as_of`` for the difference between the figure and the register on that
    day, and record it. Any date, any number of times, in any order: the same
    date again posts whatever difference remains, so a repeat of the same
    figure posts nothing. For a hand-valued asset or a loan the figure is its
    value or balance on ``as_of`` and the entry is a change in value
    (decisions 113 and 190). ``note`` (where the figure came from) goes on the
    entry beside the figure.

    On an account kept by hand or a loan or property the figure
    is compared with the whole balance, and ``basis`` is only recorded.

    ``included_ids`` (an empty list too) names the account's not cleared
    transactions that the figure includes: it is then compared with the
    cleared balance plus those, they are marked cleared, and ``basis`` is
    only recorded, since the list says which pendings count.

    Raises :class:`ledger.LedgerError` only for bad input, a future date or a
    closed account. A dry run raises exactly what the commit would, and takes
    no lock.
    """
    if not security.can_write(token.scopes):
        raise ledger.LedgerError("reconciling an account requires write scope")
    if basis not in BASES:
        raise ledger.LedgerError(f"basis must be one of: {', '.join(BASES)}")
    statement_balance = _validated_amount(statement_balance)
    today = today or clock.ledger_today()
    refuse_out_of_range(as_of, "as_of")
    _refuse_future(as_of, today)

    account = _account(session, account_id, component, lock=not dry_run)
    if account.closed_at is not None:
        raise ledger.AccountClosedError(account.path)
    target = to_ledger_sign(account.type, statement_balance)
    if not dry_run:
        # An entry the commit enters is locked first, then the watermark: from
        # there on the balance and the open items are read from one ledger.
        named = identity.resolve_many(session, included_ids or ())
        for row_id in session.scalars(
            select(Transaction.id)
            .where(id_in(Transaction.id, set(named.values())), Transaction.status == "expected")
            .order_by(Transaction.id)
        ).all():
            ledger.lock_transaction(session, row_id)
        balances.hold_still(session)
    figures = ledger_balances(session, [(account.id, as_of), (account.id, today)])
    on_date, now = figures[(account.id, as_of)], figures[(account.id, today)]
    included: Included | None = None
    if included_ids is not None:
        open_today = clearing.open_items(session, account, today, today)
        open_ = {row_id: item for row_id, item in open_today.items() if item.row.date <= as_of}
        included = _included(session, account, as_of, included_ids, open_, on_date, today)
        observed = _q(included.cleared_balance + included.total)
        observed_today = _cleared_in(now, open_today.values()) + included.total
        to_clear = [item.row.stable_id for item in included.to_mark]
    else:
        # A payment counts even if the lender never sends a matching transaction.
        whole = clearing.kept_by_hand(account) or account.type in VALUE_CHANGE_TYPES
        compared = BASIS_PENDING_INCLUSIVE if whole else basis
        observed, observed_today = on_date[compared], now[compared]
        if compared == BASIS_POSTED:
            observed = _q(_posted_with_marks(session, account, on_date, as_of, today))
            observed_today = _posted_with_marks(session, account, now, today, today)
        to_clear = clearing.to_clear(session, account, as_of, today)
    adjustment = _q(target - observed)
    previous = last_reconciled(session, [account.id]).get(account.id)
    outcome = Outcome(
        account_id=account.id,
        component=component,
        as_of=as_of,
        basis=basis,
        statement_balance=to_statement_sign(account.type, target),
        target_balance=target,
        ledger_balance=observed,
        adjustment=adjustment,
        category_path=adjustment_path(account.type) if adjustment != 0 else None,
        # The entry is dated on or before today, so it moves today's balance
        # by exactly its amount.
        balance_today=_q(observed_today + adjustment),
        last_reconciled_on=max(previous, as_of) if previous else as_of,
        reconciliation_id=None,
        adjustment_tx_id=None,
        dry_run=dry_run,
        cleared=tuple(to_clear),
        included=included,
    )
    if dry_run:
        return outcome
    return _record(
        session, account, outcome, previous=previous, token=token, note=note, today=today
    )


Kind = Literal[
    "pending_at_bank", "transfer", "split", "scheduled", "manual_transaction", "transaction"
]
KIND_LABELS: dict[Kind, str] = {
    "pending_at_bank": "Pending at the bank",
    "transfer": "Transfer",
    "split": "Split",
    "scheduled": "Scheduled transaction",
    "manual_transaction": "Manual transaction",
    "transaction": "Transaction",
}


@dataclass(frozen=True)
class OnlineBalance:
    balance: Decimal  # ledger sign, as the feed reports it
    on: date  # its ledger day, today at the latest
    includes_pending: bool


@dataclass(frozen=True)
class ListedItem:
    row: Transaction
    amount: Decimal
    kind: Kind
    transfer_account: str | None
    memo: str | None


@dataclass(frozen=True)
class NotCleared:
    account: Account
    as_of: date
    cleared_balance: Decimal
    online: OnlineBalance | None
    items: list[ListedItem]


def _online_balance(session: Session, account: Account, today: date) -> OnlineBalance | None:
    """The bank's latest balance, for an account whose balance it compares."""
    from purser.feed import drift, snapshot

    if not clearing.synced_account(account):
        return None
    report = snapshot.bank_report(session, account, today)
    if report.balance is None or report.comparison_unavailable is not None:
        return None
    on = report.balance_date
    if on is None:  # an unreadable time: the day it was fetched
        on = clock.ledger_date(report.fetched_at) if report.fetched_at else today
    return OnlineBalance(
        balance=_q(report.balance),
        on=min(on, today),
        includes_pending=snapshot.register_basis(session, account, today) != drift.POSTED_ONLY,
    )


def _kind(item: clearing.OpenItem) -> Kind:
    from purser import transfers

    row = item.row
    if item.pending_at_bank:
        return "pending_at_bank"
    if transfers.is_transfer(row):
        return "transfer"
    if row.split_account_id is not None:
        return "split"
    if row.schedule_id is not None or row.entry_terms is not None:
        return "scheduled"
    return "manual_transaction" if hand_entries.entered_by_hand(row) else "transaction"


def not_cleared(session: Session, account_id: uuid.UUID, as_of: date | None) -> NotCleared:
    """What a reconcile of the account can include (decision 457): its not
    cleared transactions dated on or before ``as_of`` (the online balance's
    date by default, else today), and the cleared balance without them."""
    from purser import memos, transfers

    today = clock.ledger_today()
    account = session.get(Account, account_id)
    if account is None:
        raise ledger.NotFoundError(f"account {account_id} not found")
    if account.is_virtual:
        raise ledger.LedgerError(f"{account.path} is a category; only real accounts reconcile")
    online = _online_balance(session, account, today)
    through = as_of or (online.on if online is not None else today)
    refuse_out_of_range(through, "as_of")
    _refuse_future(through, today)
    items = clearing.open_items(session, account, through, today)
    # Their payees and bank text, which the clearing read leaves out.
    session.scalars(
        select(Transaction)
        .where(id_in(Transaction.id, list(items)))
        .options(selectinload(Transaction.payee))
    ).all()
    figures = ledger_balances(session, [(account.id, through)])[(account.id, through)]
    notes = memos.memos_for(session, [item.row for item in items.values()])
    return NotCleared(
        account=account,
        as_of=through,
        cleared_balance=_q(_cleared_in(figures, items.values())),
        online=online,
        items=[
            ListedItem(
                row=item.row,
                amount=_q(item.amount),
                kind=_kind(item),
                transfer_account=next(
                    (
                        p.account.name
                        for p in item.row.postings
                        if not p.account.is_virtual and p.account_id != account.id
                    ),
                    None,
                )
                if transfers.is_transfer(item.row)
                else None,
                memo=notes.get(item.row.stable_id),
            )
            for item in items.values()
        ],
    )


def _figure(value: Decimal) -> str:
    """A figure for an entry's words: two decimal places unless it has more."""
    cents = value.quantize(Decimal("0.01"))
    return str(cents if cents == value else value)


def description(outcome: Outcome, note: str | None) -> str:
    """The entry's words (decision 215): the bank's figure in the account's
    statement sign and the date, with the person's note beside them."""
    text_ = f"Reconciled to {_figure(outcome.statement_balance)} on {outcome.as_of}"
    return f"{text_} ({note})" if note else text_


def category(session: Session) -> Account:
    """The Balance adjustments category, created on first use: for a
    system write such as a loan's payment-shaped feed row (decision 403)."""
    return _category(session, actor_token_id=None)


def _category(session: Session, *, actor_token_id: uuid.UUID | None) -> Account:
    try:
        category = ledger.account_by_path(session, CATEGORY_PATH)
    except ledger.NotFoundError:
        parent = ledger.ensure_category_path(session, "expenses", actor_token_id=actor_token_id)
        category = ledger.create_account(
            session,
            name=CATEGORY_NAME,
            type_="category_expense",
            parent_id=parent.id,
            path=CATEGORY_PATH,
            description=CATEGORY_DESCRIPTION,
            actor_token_id=actor_token_id,
        )
    if not category.is_virtual:
        raise ledger.LedgerError(f"{CATEGORY_PATH} exists but is not a category")
    return category


def _record(
    session: Session,
    account: Account,
    outcome: Outcome,
    *,
    previous: date | None,
    token: ApiToken,
    note: str | None = None,
    today: date,
) -> Outcome:
    if outcome.included is not None:
        # One the balance does not count yet counts from here on, as the
        # figures above have it. Its row is locked before the watermark.
        clearing.count_open(
            session, [item.row for item in outcome.included.to_mark if not item.counted], token
        )
    adjustment_tx_id: uuid.UUID | None = None
    note = note.strip() if note and note.strip() else None
    words = description(outcome, note)
    if outcome.adjustment != 0 and account.type in VALUE_CHANGE_TYPES:
        # A change in the asset's value or the loan's balance (decisions 113
        # and 190): Purser's own entry against equity.revaluation. It never
        # needs review (decision 141).
        loan = account.type == "loan"
        tx = ledger.create_flat_transaction(
            session,
            account_ref=str(account.id),
            category_ref=str(ledger.revaluation_account(session).id),
            amount=outcome.adjustment,
            date=outcome.as_of,
            payee_name=LOAN_PAYEE if loan else ASSET_PAYEE,
            description=words,
            requested_status=core.Status.POSTED,
            origin=core.Origin.SYSTEM,
            token=token,
            system_leg=True,
        )
        if tx.status != core.Status.POSTED.value:
            raise ledger.LedgerError("the value change did not post")
        adjustment_tx_id = tx.id
    elif outcome.adjustment != 0:
        category = _category(session, actor_token_id=token.id)
        # origin=system: Purser computed this row. It needs review until it is
        # recategorized, split or accepted (§4, decision 141), so a person sees
        # every plug whoever asked for the reconcile. The matcher excludes it
        # explicitly — it is not bank reality (§5).
        tx = ledger.create_flat_transaction(
            session,
            account_ref=str(account.id),
            category_ref=str(category.id),
            amount=outcome.adjustment,
            date=outcome.as_of,
            payee_name=PAYEE,
            description=words,
            requested_status=core.Status.POSTED,
            origin=core.Origin.SYSTEM,
            token=token,
        )
        # A posted row on as_of counts in BOTH bases — that is what makes the
        # target exact whichever basis was asked for. The requested status is
        # honoured (#436); the check stays as a backstop.
        if tx.status != core.Status.POSTED.value:
            raise ledger.LedgerError("the reconciliation adjustment did not post")
        adjustment_tx_id = tx.id

    row = AccountReconciliation(
        account_id=account.id,
        as_of=outcome.as_of,
        basis=outcome.basis,
        target_balance=outcome.target_balance,
        adjustment=outcome.adjustment,
        adjustment_tx_id=adjustment_tx_id,
        created_by=token.id,
    )
    session.add(row)
    session.flush()
    # The rows the statement covered, or those the caller named, are cleared in
    # the same write (decisions 393 and 457).
    clearing.store_marks(session, account.id, list(outcome.cleared), today)

    facts = {
        "reconciliation_id": str(row.id),
        "as_of": outcome.as_of.isoformat(),
        "basis": outcome.basis,
        "component": outcome.component,
        "statement_balance": str(outcome.statement_balance),
        "target_balance": str(outcome.target_balance),
        "ledger_balance": str(outcome.ledger_balance),
        "adjustment": str(outcome.adjustment),
        "adjustment_tx_id": str(adjustment_tx_id) if adjustment_tx_id else None,
    }
    if note:
        facts["note"] = note
    audit.record(
        session,
        actor_token_id=token.id,
        action="account.reconcile",
        entity_type="account",
        entity_id=account.id,
        before={"last_reconciled_on": previous.isoformat() if previous else None},
        after={
            **facts,
            "last_reconciled_on": outcome.last_reconciled_on.isoformat(),
            "cleared": [str(stable_id) for stable_id in outcome.cleared],
            **(
                {}
                if outcome.included is None
                else {
                    "cleared_balance": str(outcome.included.cleared_balance),
                    "included": [str(item.row.stable_id) for item in outcome.included.items],
                }
            ),
        },
    )
    events.emit(
        session,
        type_="account.reconciled",
        entity_type="account",
        entity_id=account.id,
        payload={"path": account.path, "currency": account.currency.strip(), **facts},
    )
    return replace(outcome, reconciliation_id=row.id, adjustment_tx_id=adjustment_tx_id)


ACCEPT_NOTE_MAX = 200


@dataclass(frozen=True)
class Acceptance:
    """A reconciliation adjustment's acceptance (decision 141)."""

    reconciliation_id: uuid.UUID
    account_id: uuid.UUID
    adjustment_tx_id: uuid.UUID
    accepted_at: datetime
    accepted_by: uuid.UUID | None
    created: bool  # this call recorded it; False = it was already accepted


def accept_adjustment(
    session: Session, *, tx_id: uuid.UUID, token: ApiToken, note: str | None = None
) -> Acceptance:
    """Accept the adjustment a reconcile posted, so it no longer needs review
    (§4, decision 141). ``tx_id`` is any row of the adjustment's lineage: the
    adjustment itself or the row a correction of it left (``lineage.ancestry``
    walks back to it). Idempotent: an accepted adjustment answers with its
    acceptance and ``created=False``. ``note`` (why it is right) goes on the
    audit row.

    Raises ``ledger.NotFoundError`` for an unknown row and
    ``ledger.LedgerError`` for a row that is no reconciliation adjustment —
    an asset's value change (decision 113) included: it never needs review."""
    from purser import lineage

    if not security.can_write(token.scopes):
        raise ledger.LedgerError("accepting a reconciliation adjustment requires write scope")
    note = note.strip() if note and note.strip() else None
    if note is not None and len(note) > ACCEPT_NOTE_MAX:
        raise ledger.LedgerError(f"note must be {ACCEPT_NOTE_MAX} characters or fewer")
    if session.get(Transaction, tx_id) is None:
        raise ledger.NotFoundError(f"transaction {tx_id} not found")
    rows = [tx_id, *lineage.ancestry(session, [tx_id])[tx_id]]
    row = session.execute(
        select(AccountReconciliation)
        .where(AccountReconciliation.adjustment_tx_id.in_(rows))
        .with_for_update()
    ).scalar_one_or_none()
    account = session.get(Account, row.account_id) if row is not None else None
    if row is None or row.adjustment_tx_id is None or account is None:
        raise ledger.LedgerError(f"transaction {tx_id} is not a reconciliation adjustment")
    if account.type in VALUE_CHANGE_TYPES:
        raise ledger.LedgerError(
            f"transaction {tx_id} is a change in {account.path}'s value, which needs no review"
        )
    if row.adjustment_accepted_at is not None:
        return Acceptance(
            reconciliation_id=row.id,
            account_id=row.account_id,
            adjustment_tx_id=row.adjustment_tx_id,
            accepted_at=row.adjustment_accepted_at,
            accepted_by=row.adjustment_accepted_by,
            created=False,
        )
    row.adjustment_accepted_at = datetime.now(UTC)
    row.adjustment_accepted_by = token.id
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id,
        action="reconciliation.adjustment_accepted",
        entity_type="account",
        entity_id=row.account_id,
        before={"adjustment_accepted_at": None},
        after={
            "reconciliation_id": str(row.id),
            "as_of": row.as_of.isoformat(),
            "adjustment": str(row.adjustment),
            "adjustment_tx_id": str(row.adjustment_tx_id),
            "transaction_id": str(tx_id),
            "adjustment_accepted_at": row.adjustment_accepted_at.isoformat(),
            **({"note": note} if note else {}),
        },
    )
    return Acceptance(
        reconciliation_id=row.id,
        account_id=row.account_id,
        adjustment_tx_id=row.adjustment_tx_id,
        accepted_at=row.adjustment_accepted_at,
        accepted_by=token.id,
        created=True,
    )
