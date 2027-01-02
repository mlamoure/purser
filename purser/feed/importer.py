"""Importer: a feed fetch's account set -> ledger rows (DESIGN §7, §4).

Identity is content_hash (external account + date + amount + normalized
description, plus the row's occurrence among identical rows in the payload)
— SimpleFIN ids are unstable and never trusted. Idempotent by construction:
a hash that already exists is skipped, so re-running any import produces zero
new rows. Two identical same-day charges in one fetch are occurrences 1 and 2,
two identities (issue #275, decision 68). The one exception to the skip is a
POSTED row whose identity an open pending holds: the bank posted that pending
without changing its date, amount or description, so the identity moves to
the posted row and the pending is superseded by it (#282) — after which the
hash is taken again and the next run skips it as usual. A posted row that
masks the pending's reference succeeds it the same way (#1595, decision 44).

The description is part of the identity, so a bank that re-describes a posted
row makes it a new identity. In a fetch's tail — rows older than its resync
overlap, which a sync reaches only while widened for an open pending — such a
row is recognised by the original it replaces and skipped as re-described
(#331, decision 74).

A bank that changes its sign convention may re-send a line the ledger holds
with the opposite raw amount: a new identity. On a hash miss, a row whose
mirror identity (the same recipe, the amount negated) a row from an earlier
fetch holds, while this payload no longer lists it, is that copy: skipped
when the original is posted, imported beside an open pending, and counted
either way (#638, decision 165, ``purser.feed.sign_changes``).

On an account with hand-tracked trades, a new row of exactly the cash of a
trade Purser posted itself, dated inside that trade's window, is the broker's
own copy: it is imported and then linked as the trade's cash in place of
Purser's row, and a pending copy is not stored (#408, decision 104).
"""

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any, Literal, get_args

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import audit, balances, ledger, lineage, tags
from purser import rules as rules_service
from purser.core import ledger as core
from purser.db import id_in
from purser.feed import envelope, movements, providers, reconcile, sign_changes
from purser.feed.providers import Provider
from purser.feed.providers import simplefin as simplefin_provider
from purser.logging import get_logger
from purser.models import Account, Event, Position, PositionEvent, Posting, RawFetch, Transaction

if TYPE_CHECKING:
    from purser import starting_balance
    from purser.models import TransactionVoid

log = get_logger(__name__)

UNCATEGORIZED_EXPENSE = "expenses.uncategorized"
UNCATEGORIZED_INCOME = "income.uncategorized"

# Every sync re-fetches at least this many days behind its previous fetch so
# pending->posted transitions land (DESIGN §7.1). A row older than the overlap
# of the fetch that delivered it is in that fetch's tail (#331, decision 74).
RESYNC_OVERLAP_DAYS = 7


def _uncategorized(session: Session, *, income: bool) -> Account:
    path = UNCATEGORIZED_INCOME if income else UNCATEGORIZED_EXPENSE
    account = session.execute(select(Account).where(Account.path == path)).scalar_one_or_none()
    if account is None:
        account = ledger.create_account(
            session,
            name="Uncategorized income" if income else "Uncategorized",
            type_="category_income" if income else "category_expense",
            path=path,
            actor_token_id=None,
        )
    return account


def category_for_new_row(
    session: Session, *, payee_name: str | None, account: Account, income: bool
) -> tuple[Account, bool]:
    """Deterministic categorization at import time (DESIGN §11): a row is
    BORN categorized when payee memory has an answer for its payee on
    ``account`` for money going its way (``income``: money in), so no
    posted-row correction is ever needed. Returns (category, from_memory);
    with no answer, the uncategorized placeholder of the row's sign."""
    if payee_name:
        # Function-local import: categorize imports this module's constants.
        from purser import categorize

        payee = ledger.resolve_payee(session, payee_name)
        remembered = categorize.payee_memory(session, payee.id, account=account, inflow=income)
        if remembered is not None:
            category = session.get(Account, remembered)
            if category is not None:
                return category, True
    return _uncategorized(session, income=income), False


def _tx_date(sf_tx: dict[str, Any]) -> datetime:
    return envelope.row_time(sf_tx)


# Counters of the void paths (decision 174), present in a result only when
# nonzero: ``skipped_voided`` (the bank's pending re-sends of a pending a
# person voided) and ``voids_reapplied`` (a kept void re-applied to a
# replayed row).
VOID_COUNTERS = ("skipped_voided", "voids_reapplied")


def _row_hashes(sf_account: dict[str, Any], provider: Provider | None = None) -> list[str]:
    """The stored identity of every transaction in one account's payload, in
    payload order, by the recipe of the provider that fetched it (#688): for
    SimpleFIN (the default) the content recipe (DESIGN §7.1, decision 68). No
    account set carries the reserved ``identity`` row key yet. A Plaid account
    set carries no rows in slice 1b and its provider refuses any, so a Plaid
    fetch never takes SimpleFIN's recipe.

    The import loop and the vanished-pending sweep both read this one list,
    so a pending's stored identity and the identity the sweep looks for
    cannot drift apart.
    """
    return (provider or simplefin_provider.PROVIDER).row_identities(sf_account)


def _mirror_hashes(
    sf_account: dict[str, Any], provider: Provider | None = None
) -> list[str | None]:
    """Each row's mirror identity, in payload order: the identity the same
    bank line would have with the opposite raw amount, which the sign-change
    guard looks the ledger up by (#638, decision 165). It comes from the
    provider's identity recipe (#688): SimpleFIN's content recipe always has
    one, while a row a provider identifies by a stable id has none (None),
    and the guard passes over it."""
    return (provider or simplefin_provider.PROVIDER).mirror_identities(sf_account)


def import_fetch(
    session: Session,
    raw_fetch: RawFetch,
    *,
    window_start: date | None = None,
    replay: bool = False,
    tail_before: date | None = None,
    notify_sign_changes: bool = True,
) -> dict[str, Any]:
    """Import every mapped account's transactions from an archived payload.

    Safe to run repeatedly over the same or overlapping payloads.

    ``window_start`` is the first date the payload covers (the ``start`` the
    fetch was made with). When set, vanished-pending reconciliation only
    considers pendings dated inside the window — a pending older than the
    window is absent from the payload because it wasn't fetched, not because
    the bank dropped it. When ``None`` (archive re-imports, e.g. after mapping
    an account), reconciliation is skipped entirely: those re-imports are about
    importing rows for a newly mapped account, not pending lifecycle. A posted
    row that takes over its pending's own identity is not reconciliation — it
    is the row itself saying it posted — so it supersedes the pending on every
    import path (#282); those voids count in ``voided_pendings`` too.

    ``replay`` is set by the archive replay (decision 45) only: it re-derives
    ledger rows and records no holdings snapshot and no reported balance.
    Those describe the moment the fetch was made, which the live import
    already recorded, and ``_record_reported_balance`` moves an asset or loan
    to the fetch's balance, so replaying an old fetch would move it back to
    an old figure (#328).

    ``tail_before`` starts the payload's tail: posted rows dated before it are
    checked for re-description (#331, decision 74) and counted in
    ``skipped_redescribed``, with one entry per skipped row in ``redescribed``.
    A sync passes the start its resync overlap would have had, so only rows
    its widening reached are checked. Any other import of a fetch (backfill,
    map re-import, replay) takes the overlap behind the fetch itself:
    ``fetched_at`` less ``RESYNC_OVERLAP_DAYS``. That is never earlier than
    the boundary the fetch's sync used, so re-importing an archived fetch
    skips at least what its sync skipped, and import stays idempotent on
    every path.

    Rows the sign-change guard saw (#638, decision 165) are counted in
    ``sign_changed`` (and ``skipped_sign_changed`` for those skipped), listed
    in ``sign_changes``, and told to the person (``sign_changes.notify``)
    unless this is a replay or the caller passes ``notify_sign_changes=False``
    to tell them once for several fetches (a sync and its gap windows).
    """
    if raw_fetch.bank_link_check:
        raise ValueError("Bank link verification is outside the import archive")
    payload = envelope.load(raw_fetch)  # the fetch's account set, decrypted once (#688)
    if tail_before is None:
        tail_before = raw_fetch.fetched_at.date() - timedelta(days=RESYNC_OVERLAP_DAYS)
    stats: dict[str, Any] = {
        "imported": 0,
        "skipped": 0,
        "skipped_zero_amount": 0,
        "skipped_before_feed_start": 0,
        "skipped_masked_duplicate": 0,
        "skipped_redescribed": 0,
        "sign_changed": 0,
        "skipped_sign_changed": 0,
        "unmapped_accounts": 0,
        "voided_pendings": 0,
        "holdings_snapshots": 0,
        "holdings_skipped_manual": 0,
        "manual_period_rows_deleted": 0,
        "manual_period_tombstones": 0,
        "skipped_ambiguous_accounts": 0,
        "linked_trade_cash": 0,
        "skipped_trade_cash_pending": 0,
    }
    redescribed: list[dict[str, str]] = []
    sign_changed: list[dict[str, str]] = []

    mapped: dict[str, Account] = {}
    # Feed-mapped assets and loans: moved to their reported balance after
    # the passes below (decisions 113 and 190).
    reported: list[tuple[dict[str, Any], Account]] = []
    # Brokerage accounts whose first cash rows this import brings, with the
    # figure taken before they landed (decision 194).
    landings: list[tuple[Account, starting_balance.Landing]] = []
    # Lock order is account before watermark (decision 88, #413): the
    # connection's accounts are locked here, in id order, before anything
    # below marks the balance watermark, so holdings_source and the manual
    # period are read and ended under the same lock a source switch takes.
    reconcile.lock_pending_replacements(
        session,
        set(
            session.scalars(
                select(Account.id).where(Account.connection_id == raw_fetch.connection_id)
            )
        ),
    )
    # One load per fetch: rules number in the tens and the narrative columns
    # need decrypting, so this must not be per-row (#174, decision 46).
    active_rules = rules_service.load_active(session)

    # A Plaid fetch's investment transactions (#688 slice 2): what the call
    # answered, and what this import did with them, reported only for such a
    # fetch, so every other import answers exactly as before.
    investment = _investment_block(payload)
    ambiguous = envelope.duplicate_account_ids(payload)
    staged: dict[uuid.UUID, Transaction] = {}
    tagged: dict[uuid.UUID, list[Transaction]] = {}
    masked_pending_ids: set[uuid.UUID] = set()
    for sf_account in payload.get("accounts", []):
        if sf_account["id"] in ambiguous:
            # Two logins delivered accounts under one id (v2 ids are unique
            # per connection only): never merge them onto one ledger account.
            stats["skipped_ambiguous_accounts"] += 1
            continue
        account = session.execute(
            select(Account).where(
                Account.connection_id == raw_fetch.connection_id,
                Account.external_id == sf_account["id"],
            )
        ).scalar_one_or_none()
        if account is None:
            stats["unmapped_accounts"] += 1
            continue
        mapped[sf_account["id"]] = account
        held_first = False
        landing = None
        if investment is not None:
            # A Plaid fetch (#688 slice 2): the day's holdings set first, so
            # the starting balance a history sets reads the set this fetch
            # stored; then the share movements; then the cash rows, which
            # never wait.
            if not replay:
                _holdings_into(stats, _import_holdings(session, raw_fetch, sf_account, account))
                _record_reported_balance(session, raw_fetch, sf_account, account)
                held_first = True
            if account.holdings_source == "manual":
                _hand_tracked_feed_start(session, account)
            else:
                record_movements(session, raw_fetch, sf_account, account, investment)
            for reason, n in (sf_account.get(envelope.SKIPPED_ROWS) or {}).items():
                investment["skipped"][reason] = investment["skipped"].get(reason, 0) + int(n)
            if not replay:
                landing = _landing(session, raw_fetch, sf_account, account)
        rows_account = sf_account
        if investment is not None and account.currency.strip() != _ledger_currency(session):
            # A fetch that states investment history (``envelope.HISTORY``):
            # an account in another currency than the ledger's cannot book
            # its cash against the ledger's categories (v1 has no FX), so it
            # takes its holdings and share movements only (decision 194).
            rows_account = {**sf_account, "transactions": []}
        stats_account = _import_account(
            session,
            raw_fetch,
            rows_account,
            account,
            active_rules,
            tail_before=tail_before,
            redescribed=redescribed,
            sign_changed=sign_changed,
            masked_pending_ids=masked_pending_ids,
            investment=investment,
            staged=staged,
            tagged=tagged,
            window_start=window_start,
        )
        if landing is not None and stats_account["imported"]:
            landings.append((account, landing))
        stats["imported"] += stats_account["imported"]
        stats["skipped"] += stats_account["skipped"]
        stats["skipped_zero_amount"] += stats_account["skipped_zero_amount"]
        stats["skipped_before_feed_start"] += stats_account["skipped_before_feed_start"]
        stats["skipped_masked_duplicate"] += stats_account["skipped_masked_duplicate"]
        stats["skipped_redescribed"] += stats_account["skipped_redescribed"]
        stats["sign_changed"] += stats_account["sign_changed"]
        stats["skipped_sign_changed"] += stats_account["skipped_sign_changed"]
        stats["voided_pendings"] += stats_account["voided_pendings"]
        stats["linked_trade_cash"] += stats_account["linked_trade_cash"]
        stats["skipped_trade_cash_pending"] += stats_account["skipped_trade_cash_pending"]
        # The void counters (decision 174) appear only when nonzero, so an
        # import without voids answers exactly as before (#688's
        # characterisation compares the whole result).
        for key in VOID_COUNTERS:
            if stats_account.get(key):
                stats[key] = stats.get(key, 0) + stats_account[key]
        # Point-in-time facts the live import already recorded (#328).
        if not replay and not held_first:
            _holdings_into(stats, _import_holdings(session, raw_fetch, sf_account, account))
            reported.append((sf_account, account))

    if window_start is not None:
        stats["voided_pendings"] += _reconcile_vanished_pendings(
            session,
            payload,
            mapped,
            window_start,
            providers.of_fetch(raw_fetch),
            raw_fetch_id=raw_fetch.id,
            masked_pending_ids=masked_pending_ids,
            staged=staged,
        )

    for row in staged.values():
        reconcile.finish_feed_post(session, row)

    # The tags rules add (#1728), once each row has the identity it keeps: a
    # posted row may have taken its pending's, with the tags somebody took off
    # it. Before the passes below, which carry a row's tags along.
    tags.from_rules(
        session,
        [
            tags.RuleMatches(rule.id, {row.stable_id for row in tagged[rule.id]})
            for rule in active_rules
            if rule.id in tagged
        ],
        token_id=None,
    )

    # A merge whose record row was a pending the bank has since posted or
    # dropped (#1042 A4): its posted successor takes its place at the same
    # amount, else the merge is undone and its entries wait again.
    from purser import merges

    carried = merges.carry_pending_records(
        session, account_ids=[account.id for account in mapped.values()]
    )
    for key, value in carried.items():
        if value:
            stats[key] = value
    # A row that settles a waiting split entry with certainty is matched to
    # it (#1042 A2, decision 185): after the pending reconciliation, BEFORE
    # the transfer pass (the person's split line wins over the name-signal
    # heuristic) and before the caller's drift check and true-up, which so
    # never see it counted twice. Function-local, like every service import
    # of the feed layer.
    from purser import split_backing

    # Reported only when something was settled, so an import that settles
    # nothing answers exactly as before (the seam characterisation, #688).
    attached = split_backing.settle_arrivals(session)
    if attached:
        stats["split_backing_attached"] = attached

    # Deterministic transfer pass AFTER reconciliation: absorb late-arriving
    # counterparts into existing transfers, then auto-link signal pairs
    # (DESIGN §5). Function-local import keeps the feed layer decoupled.
    from purser import transfers

    stats.update(transfers.auto_link_pass(session))
    # The reported-balance row of an asset or a loan is worked out after
    # this import's own passes (vanished pendings, carried merge records,
    # settled split entries, absorbed transfer sides, and the entries a
    # lender's row settles), so a row one of them changes is never counted
    # twice (decisions 190 and 469). The row has a system leg, so no later
    # pass takes it.
    from purser import assets, matching

    matching.settle_counted_entries(
        session, [a.id for _, a in reported if a.type in assets.VALUE_CHANGE_TYPES]
    )
    for sf_account, account in reported:
        _record_reported_balance(session, raw_fetch, sf_account, account)
    # A brokerage account's first rows are in, and so are this import's own
    # passes over them (a row absorbed into a person's transfer, a settled
    # split entry): its starting balance keeps its balance on day B at the
    # figure taken before they landed (decision 194).
    if landings:
        from purser.starting_balance import land

        for account, landing in landings:
            land(session, account=account, landing=landing)
    # What it left unlinked becomes the inbox's transfer_pair cards and the
    # transfer.candidate events (#386); its counts stay out of the import's.
    transfers.sync_candidate_suggestions(session)
    # "Split like last time?" cards for new rows from a payee a person split
    # (decision 118); never a ledger write.
    from purser import splits

    splits.sync_split_suggestions(session)
    if sign_changed and notify_sign_changes and not replay:
        # The person hears of a sign change once per original (#638): a
        # replay re-derives what the live import already reported.
        sign_changes.notify(session, sign_changed)
    # What the automatic match left (several exact rows, a transfer
    # candidate, one day's rows summing to a line) becomes split_backing
    # cards.
    split_backing.sync_cards(session)
    if investment is not None:
        stats["investment_history"] = _investment_summary(investment)
    stats["redescribed"] = redescribed  # rows, not a count: callers summing counts skip it
    stats["sign_changes"] = sign_changed  # rows too: each mirrored row the guard saw
    return stats


def _holdings_into(stats: dict[str, Any], held: "_HoldingsResult") -> None:
    stats["holdings_snapshots"] += held.created
    stats["holdings_skipped_manual"] += held.skipped_manual
    stats["manual_period_rows_deleted"] += held.period_rows_deleted
    stats["manual_period_tombstones"] += held.period_tombstones


def _investment_block(payload: dict[str, Any]) -> dict[str, Any] | None:
    """The running record of a fetch's investment transactions, when its
    provider states them (``envelope.HISTORY``); None for any other fetch."""
    for connection in payload.get("connections") or []:
        if isinstance(connection, dict) and isinstance(connection.get(envelope.HISTORY), dict):
            return {"call": dict(connection[envelope.HISTORY]), "counts": {}, "skipped": {}}
    return None


def _count(block: dict[str, Any], key: str, n: int = 1) -> None:
    if n:
        block["counts"][key] = block["counts"].get(key, 0) + n


def _ledger_currency(session: Session) -> str:
    return ledger.securities_account(session).currency.strip()


def _landing(
    session: Session, raw_fetch: RawFetch, sf_account: dict[str, Any], account: Account
) -> "starting_balance.Landing | None":
    """The figure to set the account's starting balance on, when this
    import brings it its first cash rows (``starting_balance.landing``)."""
    from purser import appsettings, starting_balance

    return starting_balance.landing(
        session,
        account=account,
        sf_account=sf_account,
        raw_fetch=raw_fetch,
        stale_days=appsettings.effective().feed_stale_days,
    )


AUTOMATIC_FEED_START = "plaid_hand_tracked"


def _hand_tracked_feed_start(session: Session, account: Account) -> None:
    """A hand-tracked account a Plaid link feeds takes Plaid's cash rows only
    from the day it took them on (#688 slice 2): what came before is the
    person's own entries, which the feed would count twice. Set once, to the
    ledger day, audited; a person moves it earlier deliberately through the
    account's feed start."""
    if account.feed_start is not None:
        return
    from purser import clock

    account.feed_start = clock.ledger_today()
    session.flush()
    audit.record(
        session,
        actor_token_id=None,
        action="account.update",
        entity_type="account",
        entity_id=account.id,
        before={"feed_start": None},
        after={"feed_start": account.feed_start.isoformat(), "reason": AUTOMATIC_FEED_START},
    )


def _investment_summary(block: dict[str, Any]) -> dict[str, Any]:
    """What the sync result and its audit row say about the investment
    transactions: the call's status, then only what is nonzero."""
    out: dict[str, Any] = {"status": block["call"].get("status")}
    out.update({k: v for k, v in block["counts"].items() if v})
    if block.get("skipped"):
        out["skipped"] = block["skipped"]
    return out


@dataclass(frozen=True)
class FeedHolding:
    """One holding of a fetch as the importer stores it in
    ``holdings_snapshots``. The balance true-up reads a fetch's holdings
    through the same function, so it compares a stored set with exactly what
    the importer would have stored (decision 130)."""

    symbol: str
    quantity: Decimal | None
    cost_basis: Decimal | None
    market_value: Decimal | None


def holdings_day(raw_fetch: RawFetch) -> date:
    """The day a fetch's holdings are stored under: the ledger day of the
    fetch (#1465, decision 402), as a loan's or a property's reported balance
    is dated. A fetch in the household's evening is that day's, never the
    next UTC day's."""
    from purser import clock

    return clock.ledger_date(raw_fetch.fetched_at)


def holding_symbol(holding: dict[str, Any]) -> str:
    return str(holding.get("symbol") or holding.get("description") or "UNKNOWN")


# What an account's feed's ``cost_basis`` is when it is neither shares x
# purchase price nor the purchase price itself (``accounts.feed_cost_basis``,
# decision 339): the holding's total (SimpleFIN's convention, the default), the
# cost per share, or a figure not to use.
CostBasisIs = Literal["total", "per_share", "ignore"]
COST_BASIS_IS: tuple[str, ...] = get_args(CostBasisIs)


# A figure rounded to the cent is off by at most half a cent: a purchase price
# by that much a share, a total by that much once.
PRICE_ROUNDING = Decimal("0.005")


def _figure(holding: dict[str, Any], key: str) -> Decimal | None:
    """A missing, empty or zero-like (falsy) figure is NULL."""
    return Decimal(str(holding[key])) if holding.get(key) else None


def _total(quantity: Decimal, per_share: Decimal) -> Decimal:
    """A per-share figure times the share count, rounded to the basis
    column's four places as Postgres rounds (half away from zero)."""
    return (quantity * per_share).quantize(core.QUANT, ROUND_HALF_UP)


def feed_holding(holding: dict[str, Any], *, cost_basis_is: str) -> FeedHolding:
    """A missing, empty or zero-like (falsy) figure is stored as NULL; a
    zero purchase price is no price.

    The cost basis stored is the holding's total (decision 339). SimpleFIN
    sends ``cost_basis`` as the total and ``purchase_price`` per share, but
    some institutions put the per-share cost in ``cost_basis``, and a
    ``purchase_price`` need not be the average cost (a last buy's price):

    1. no ``cost_basis``: ``shares`` times ``purchase_price`` when both are
       sent and the setting is not ``ignore``, else unknown;
    2. a ``cost_basis`` within cent-rounding of ``shares`` times
       ``purchase_price`` (within ``shares`` x 0.005 for the price plus 0.005
       for the total) is the total, kept as sent;
    3. else a ``cost_basis`` equal to ``purchase_price`` is per share (times
       ``shares``; unknown without them);
    4. else ``cost_basis`` as the account's setting ``cost_basis_is`` reads
       it: ``total`` as sent, ``per_share`` times ``shares``, ``ignore`` NULL.
    """
    quantity = _figure(holding, "shares")
    sent = _figure(holding, "cost_basis")
    price = _figure(holding, "purchase_price") or None
    basis: Decimal | None
    if sent is None:
        basis = (
            _total(quantity, price)
            if quantity is not None and price is not None and cost_basis_is != "ignore"
            else None
        )
    elif (
        quantity is not None
        and price is not None
        and abs(sent - quantity * price) <= abs(quantity) * PRICE_ROUNDING + PRICE_ROUNDING
    ):
        basis = sent
    elif sent == price or cost_basis_is == "per_share":
        basis = _total(quantity, sent) if quantity is not None else None
    elif cost_basis_is == "ignore":
        basis = None
    else:
        basis = sent
    return FeedHolding(
        symbol=holding_symbol(holding),
        quantity=quantity,
        cost_basis=basis,
        market_value=_figure(holding, "market_value"),
    )


@dataclass
class _HoldingsResult:
    created: int = 0
    skipped_manual: int = 0
    period_rows_deleted: int = 0
    period_tombstones: int = 0


def _import_holdings(
    session: Session,
    raw_fetch: RawFetch,
    sf_account: dict[str, Any],
    account: Account,
) -> _HoldingsResult:
    """Holdings snapshots from the feed (DESIGN §8): one set per
    (account, as_of, symbol); no lot accounting in v1. The caller holds the
    account's lock (``import_fetch``), so ``holdings_source`` and the period
    state are read fresh.

    An account whose holdings are tracked by hand (``holdings_source =
    'manual'``, decision 88) takes no feed snapshot at all: its holdings come
    from its positions, one source per account, so the newest snapshot set is
    always complete. Its feed holdings are counted as skipped; the raw fetch
    still archives them, and its cash transactions import as usual.

    Back on the feed:

    - a fetch taken before the last switch (``holdings_source_changed_at``),
      re-imported later, adds nothing on a date the set in effect
      (``networth.holdings_set_on``) tracks by hand: that date belongs to the
      manual period;
    - the first fetch taken after the switch, while the manual period is
      still open, ends it (``projection.end_manual_period``, audited): the
      manual rows from its date on go, a manual tombstone ends each
      hand-tracked position it does not report, and its set imports;
    - every fetch imports its set as usual. A date holds the feed's rows
      plus, on the period-end date only, manual tombstones for the symbols
      the feed does not report: a later fetch that day reporting such a
      symbol replaces its tombstone. At most one row per (account, date,
      symbol)."""
    from purser.holdings import projection
    from purser.models import HoldingsSnapshot
    from purser.networth import holdings_set_on

    result = _HoldingsResult()
    holdings = sf_account.get("holdings", []) or []
    if account.holdings_source == "manual":
        result.skipped_manual = len(holdings)
        return result
    as_of = holdings_day(raw_fetch)
    symbols = [holding_symbol(holding) for holding in holdings]
    switched_at = account.holdings_source_changed_at
    taken_before_switch = switched_at is not None and raw_fetch.fetched_at <= switched_at
    if taken_before_switch:
        in_effect = holdings_set_on(session, account.id, as_of)
        if in_effect and all(h.source == "manual" for h in in_effect):
            result.skipped_manual = len(holdings)
            return result
    elif account.manual_period_open:
        result.period_rows_deleted, result.period_tombstones = projection.end_manual_period(
            session, account, as_of, reported=set(symbols), raw_fetch_id=raw_fetch.id
        )
    changed = bool(result.period_rows_deleted or result.period_tombstones)
    for holding, symbol in zip(holdings, symbols, strict=True):
        existing = list(
            session.execute(
                select(HoldingsSnapshot).where(
                    HoldingsSnapshot.account_id == account.id,
                    HoldingsSnapshot.as_of == as_of,
                    HoldingsSnapshot.symbol == symbol,
                )
            ).scalars()
        )
        if any(row.source == "feed" or row.quantity != 0 for row in existing):
            continue  # the date's row for the symbol: feed rows dedup per symbol
        for tombstone in existing:  # the feed reports a symbol it had ended
            session.delete(tombstone)
            changed = True
        session.flush()
        stored = feed_holding(holding, cost_basis_is=account.feed_cost_basis)
        session.add(
            HoldingsSnapshot(
                account_id=account.id,
                as_of=as_of,
                symbol=symbol,
                quantity=stored.quantity,
                cost_basis=stored.cost_basis,
                market_value=stored.market_value,
                raw_fetch_id=raw_fetch.id,
            )
        )
        session.flush()
        result.created += 1
    if result.created or changed:
        balances.mark_dirty(session, as_of, networth_only=True)
    session.flush()
    return result


def _record_reported_balance(
    session: Session,
    raw_fetch: RawFetch,
    sf_account: dict[str, Any],
    account: Account,
) -> None:
    """A feed-mapped hand-valued asset (property, decision 113) or loan
    (decision 190) is a ledger moved to the balance its feed reports: when
    the reported balance differs from the register on the fetch's ledger
    day, one value change for the difference. Entries a person or a schedule
    makes on the account are kept; the row covers whatever the feed's figure
    does not agree with, at every fetch. The whole register is compared,
    entries no bank row settled included: leaving one out would count it a
    second time in the difference (decision 469). Re-importing a fetch posts
    nothing."""
    from purser import assets, clock, reconciliation

    if account.type not in assets.VALUE_CHANGE_TYPES or sf_account.get("balance") is None:
        return
    if account.closed_at is not None:
        return
    reported = core.quantize(Decimal(str(sf_account["balance"])))
    on = clock.ledger_date(raw_fetch.fetched_at)
    session.flush()  # the balance is read by plain SQL, which does not flush
    held = reconciliation.ledger_balance(
        session, account.id, on, reconciliation.BASIS_PENDING_INCLUSIVE
    )
    if reported != held:
        assets.record_value_change(
            session,
            account_ref=str(account.id),
            as_of=on,
            amount=reported - held,
            token=None,
            note="Balance the lender reported"
            if account.type == "loan"
            else "Balance the bank reported",
            origin=core.Origin.IMPORT,
            today=max(on, clock.ledger_today()),
            lock=False,
        )
    session.flush()


def _import_account(
    session: Session,
    raw_fetch: RawFetch,
    sf_account: dict[str, Any],
    account: Account,
    active_rules: list[rules_service.LoadedRule] | None = None,
    *,
    tail_before: date,
    redescribed: list[dict[str, str]],
    sign_changed: list[dict[str, str]],
    masked_pending_ids: set[uuid.UUID],
    investment: dict[str, Any] | None = None,
    staged: dict[uuid.UUID, Transaction] | None = None,
    tagged: dict[uuid.UUID, list[Transaction]],
    window_start: date | None = None,
) -> dict[str, int]:
    stats = {
        "imported": 0,
        "skipped": 0,
        "skipped_zero_amount": 0,
        "skipped_before_feed_start": 0,
        "skipped_masked_duplicate": 0,
        "skipped_redescribed": 0,
        "sign_changed": 0,
        "skipped_sign_changed": 0,
        "voided_pendings": 0,
        "linked_trade_cash": 0,
        "skipped_trade_cash_pending": 0,
    }
    transactions = sf_account.get("transactions", [])
    # Hand-tracked trades on this account (decision 103): only then can a new
    # row be the broker's copy of a trade's cash. One query per account.
    trades_here = (
        session.execute(
            select(PositionEvent.id)
            .join(Position, Position.id == PositionEvent.position_id)
            .where(Position.account_id == account.id, PositionEvent.transaction_id.is_not(None))
            .limit(1)
        ).first()
        is not None
    )
    # Every row's identity up front: the occurrence ordinal of a row depends
    # on the identical rows before it in the payload (#275, decision 68).
    provider = providers.of_fetch(raw_fetch)
    hashes = _row_hashes(sf_account, provider)
    mirrors = _mirror_hashes(sf_account, provider)
    listing = _PayloadListing.of(transactions, hashes, invert=account.feed_invert, mirrors=mirrors)
    linked = reconcile.linked_pendings(session, [account.id], hashes=set(hashes)) if hashes else {}
    converted_receipts = (
        reconcile.converted_pending_receipts(session, [account.id], include_open=True)
        if hashes
        else {}
    )
    pending_amounts = (
        reconcile.pending_amounts(
            session, account.id, window_start, listing.pending, converted_ids=converted_receipts
        )
        if window_start is not None and transactions
        else set()
    )
    replaced: set[uuid.UUID] = set()  # originals already matched to a re-described row
    answered: set[uuid.UUID] = set()  # rows already matched to a masked posted copy
    for sf_tx, tx_hash, mirror_hash in zip(transactions, hashes, mirrors, strict=True):
        tx_date = _tx_date(sf_tx).date()
        # A provider that states its own row id (Plaid, #688 slice 2): the
        # content heuristics below (masked references, re-description) exist
        # because a content identity changes with the text; an id does not.
        stated_id = bool(sf_tx.get("identity"))
        if account.feed_start is not None and tx_date < account.feed_start:
            # Per-account feed sync-from (issue #154, decision 40): rows dated
            # strictly before the boundary belong to manual imports (the
            # mirror of decision 35's cutoff — manual < boundary <= feed).
            # Skipping HERE, at the single chokepoint every feed path shares,
            # means the row never exists for auto_link_pass to pair — the
            # 2026-07-14 latch-reset incident's core fix. Window scoping comes
            # before content classification, so a pre-boundary zero-amount row
            # counts here, not below.
            stats["skipped_before_feed_start"] += 1
            continue
        amount = Decimal(str(sf_tx["amount"]))
        if amount == 0:
            # Investment feeds (brokerages) send zero-amount
            # marker rows; the ledger's nonzero invariant rightly refuses
            # them, so filter here — same call the CSV planner makes for
            # Quicken exports (skipped_zero_amount, #144/#147). Issue #151.
            stats["skipped_zero_amount"] += 1
            continue
        description = str(sf_tx.get("description") or "")
        is_pending = bool(sf_tx.get("pending"))
        # Columns only: nearly every row of a re-fetch is a hit, and loading the
        # entity would decrypt its narrative for nothing.
        holder = session.execute(
            select(
                Transaction.id, Transaction.status, Transaction.origin, Transaction.superseded_by
            ).where(Transaction.content_hash == tx_hash)
        ).one_or_none()
        posted_twin: Transaction | None = None
        voided_pending = None
        vanished = False
        if holder is not None:
            if staged is not None and holder.id in staged:
                stats["skipped"] += 1
                continue
            from purser import voids

            linked_receipt = linked.get(holder.id)
            if not is_pending and (
                (holder.status == "posted" and holder.id in converted_receipts)
                or (linked_receipt is not None and linked_receipt.locally_posted)
            ):
                reconcile.record_bank_post(session, holder.id, account, raw_fetch.id, tx_date)
                stats["skipped"] += 1
                continue
            if not is_pending and holder.status == core.Status.VOID.value:
                # A pending a person voided never holds back its posted form
                # (decision 174): the posted row takes the identity over as
                # from an open pending (#282, decision 70), and the void is
                # closed as posted below.
                voided_pending = voids.pending_void_of(session, holder.id, account.id)
                # Nor does one the bank dropped in an earlier fetch (#1595).
                vanished = (
                    voided_pending is None
                    and holder.superseded_by is None
                    and _vanished(session, holder.id, account)
                )
            if not (voided_pending or vanished) and (
                is_pending
                or (
                    holder.id not in linked
                    and not _is_open_pending_on(
                        session,
                        holder.id,
                        status=holder.status,
                        origin=holder.origin,
                        account=account,
                    )
                )
            ):
                stats["skipped"] += 1
                if is_pending and voids.voided_ids(session, [holder.id]):
                    # The bank still lists, as a pending, a pending a person
                    # voided: it stays voided (decision 174).
                    stats["skipped_voided"] = stats.get("skipped_voided", 0) + 1
                continue
            # The bank posted an open pending without changing its date,
            # amount or description (#282): same identity, so the posted row
            # used to be skipped as a duplicate and the pending then voided
            # as vanished — the transaction lost. The identity MOVES to the
            # posted row created below (decision 29's unlink precedent: that
            # row now IS the bank line) and the pending is superseded by it,
            # exactly as when the posted row rehashes.
            posted_twin = session.get(Transaction, holder.id)
            assert posted_twin is not None
        elif not is_pending and mirror_hash is not None:
            # The bank re-sent a line the ledger holds with its sign flipped
            # (#638, decision 165): an exact identity comparison on the raw
            # amount, before feed_invert. Posted incoming rows only: a bank
            # that changed its convention re-sends what it posted, and a
            # pending is dated by when it was made, so a pending refund could
            # mirror a posted charge. A posted original stands, so the copy is
            # skipped; an open pending one imports as before, or the pending
            # sweep could void the only copy. A posted line a person voided
            # (decision 174) is skipped too: the copy is that line; a voided
            # pending's copy imports, as an open pending's does. Counted
            # either way.
            mirrored = sign_changes.mirrored_original(
                session, raw_fetch, account, mirror_hash=mirror_hash, listed=listing.identities
            )
            if mirrored is not None:
                stats["sign_changed"] += 1
                sign_changed.append(
                    mirrored.record(account, raw_fetch, tx_date, Decimal(str(sf_tx["amount"])))
                )
                if mirrored.skip:
                    stats["skipped_sign_changed"] += 1
                    continue

        if account.feed_invert:
            # Sign inversion (issue #170, decision 43) applies strictly AFTER
            # hashing: content identity is the bytes the bank sent, so a flag
            # flip never re-imports history, and _current_pending_hashes
            # (raw-amount-based) keeps matching stored hashes. Only the
            # ledger amount — and the income/expense classification below —
            # see the corrected sign.
            amount = -amount

        if not stated_id and posted_twin is None:
            masked_matches = _masked_duplicates(session, account, tx_date, amount, description)
            if masked_matches and is_pending:
                # The user can post one of these rows before the sweep.
                masked_pending_ids.update(masked_matches)
                stats["skipped_masked_duplicate"] += 1
                continue
            if masked_matches:
                masked_id = next(iter(masked_matches)) if len(masked_matches) == 1 else None
                if masked_id is not None and masked_id not in converted_receipts:
                    linked.update(
                        reconcile.linked_pendings(session, [account.id], receipt_ids={masked_id})
                    )
                if masked_id is None or (
                    masked_id not in converted_receipts and masked_id not in linked
                ):
                    # An ordinary pending the bank posted (#1595): the row
                    # below takes its place, as under the same identity above.
                    masked_id, voided_pending, vanished = _pending_posted_masked(
                        session,
                        account,
                        masked_matches,
                        listing=listing,
                        answered=answered,
                        linked=linked,
                        converted=converted_receipts.keys(),
                    )
                if masked_id is None:
                    stats["skipped_masked_duplicate"] += 1
                    continue
                # Decision 44 recognizes the masked reference as the same
                # bank line. Its ledger status may have changed during sync.
                linked_receipt = linked.get(masked_id)
                status = session.scalar(
                    select(Transaction.status).where(Transaction.id == masked_id)
                )
                if status == "posted" or (
                    linked_receipt is not None and linked_receipt.locally_posted
                ):
                    reconcile.record_bank_post(session, masked_id, account, raw_fetch.id, tx_date)
                    stats["skipped_masked_duplicate"] += 1
                    continue
                if status == "pending" or linked_receipt or voided_pending or vanished:
                    posted_twin = session.get_one(Transaction, masked_id)

        # A closed pending (voided, or dropped by the bank) is no evidence that
        # its charge is missing: it may have posted under other words, so its
        # posted copy is checked in the resync overlap too (#1595).
        if (
            not stated_id
            and not is_pending
            and (
                (posted_twin is None and tx_date < tail_before)
                or voided_pending is not None
                or vanished
            )
        ):
            original = _redescribed_original(
                session,
                raw_fetch,
                account,
                tx_date=tx_date,
                amount=amount,
                description=description,
                listing=listing,
                replaced=replaced | converted_receipts.keys(),
                staged=staged,
            )
            if original is not None:
                # The bank re-described a row the ledger already holds
                # (#331, decision 74): skip the copy. Also post-invert, like
                # the masked guard above — the original is a ledger row.
                replaced.add(original.id)
                stats["skipped_redescribed"] += 1
                redescribed.append(
                    {
                        "account_id": str(account.id),
                        "date": tx_date.isoformat(),
                        "amount": str(core.quantize(amount)),
                        "original_id": str(original.id),
                    }
                )
                continue

        if posted_twin is not None:
            # Release the unique index before the posted row claims it.
            posted_twin.content_hash = None
            session.flush()

        payee_name = sf_tx.get("payee") or description or None
        # The bank's own payee text, before any rename rule (#1484).
        bank_payee = payee_name

        # The broker's own copy of a trade's cash Purser already posted (#408,
        # decision 103): imported as usual below, then linked as the trade's
        # cash in place of Purser's row, so the money is never counted twice.
        taking_over = None
        if posted_twin is None and trades_here:
            from purser.holdings import cash as trade_cash

            taking_over = trade_cash.unclaimed_cash(
                session, account, amount=core.quantize(amount), on=tx_date, taken_too=is_pending
            )
            if taking_over is not None and is_pending:
                # A pending copy is not stored (a link takes a posted row):
                # the posted row the bank books later takes over instead.
                stats["skipped_trade_cash_pending"] += 1
                continue

        # Deterministic rules shape the row before it is created (#174,
        # decision 46): rename FIRST, so payee memory below is consulted on
        # the friendly payee — several raw descriptors renamed onto one payee
        # make that payee's memory stronger. This sits strictly AFTER hashing
        # and dedup, so a rule can never re-import history (decision 43).
        shaped = rules_service.shape_new_row(
            active_rules if active_rules is not None else [],
            account_id=account.id,
            amount=amount,
            when=tx_date,
            payee_name=payee_name,
            description=description or None,
        )
        if posted_twin is not None:
            from purser import matching

            if matching.scheduled_transfer_holds(session, only=[posted_twin.id]):
                shaped = shaped.without_category(for_the_pass=True)
        payee_name = shaped.payee_name
        rule_category = shaped.category_id

        from_memory = False
        defaulted = False
        system_leg = False
        if rule_category is not None:
            category = ledger.resolve_account(session, str(rule_category))
            if category.path == ledger.SECURITIES_PATH:
                # A rule marks the row a securities trade (decision 119): only
                # on a feed-holdings brokerage account, which the rule's scope
                # names; an account switched to hand-tracked holdings since
                # takes no answer, and the row is categorized as if no rule
                # matched.
                if ledger.securities_trade_refusal(account) is None:
                    system_leg = True
                else:
                    rule_category = None
                    shaped = shaped.without_category(for_the_pass=False)
        if (
            rule_category is None
            and sf_tx.get(envelope.TRADE)
            and ledger.securities_trade_refusal(account) is None
        ):
            # The provider states a buy, a sale or a cancellation (its
            # structured type, never its wording), so the row is born a
            # securities trade on an account whose holdings come from the
            # feed (#688 slice 2, amending decision 119; a cancellation,
            # decision 193): a mark a person can change like any
            # category. A person's
            # categorize rule still comes first; an account whose holdings
            # are entered in Purser refuses the mark, as for a person.
            category = ledger.securities_account(session)
            system_leg = True
            rule_category = None
        elif rule_category is None:
            category, from_memory = category_for_new_row(
                session,
                payee_name=None if shaped.for_the_pass else payee_name,
                account=account,
                income=amount > 0,
            )
            if account.type == "loan" and amount > 0 and not from_memory:
                # A row that pays a loan down repeats a payment the paying
                # account books (decision 403): it is born in Balance
                # adjustments, never income, and asks nothing; a charge
                # (interest, a fee, a draw) adds to the debt and still asks.
                # A categorize rule and a provider-stated trade are decided
                # above and never reach here; payee memory wins over it.
                from purser import reconciliation

                category = reconciliation.category(session)
                defaulted = True
        from purser import voids

        stage_posted = (
            not is_pending
            and voided_pending is None
            and not vanished
            and taking_over is None
            and (posted_twin is not None or core.quantize(amount) in pending_amounts)
            and voids.orphaned_feed_void(session, account.id, tx_hash) is None
        )
        tx = ledger.create_flat_transaction(
            session,
            account_ref=str(account.id),
            category_ref=str(category.id),
            amount=amount,
            date=tx_date,
            payee_name=payee_name,
            description=description or None,
            requested_status=core.Status.PENDING if is_pending else core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
            source_fetch_id=raw_fetch.id,
            content_hash=tx_hash,
            system_leg=system_leg,
            stable_id=(
                posted_twin.stable_id
                if posted_twin is not None and (voided_pending or vanished)
                else None
            ),
            stage_posted=stage_posted,
        )
        same_hash_stage = {tx.id: tx} if posted_twin is not None and stage_posted else {}
        if stage_posted and posted_twin is None:
            assert staged is not None
            staged[tx.id] = tx
        if shaped.applied:
            rules_service.mark_applied(session, shaped.applied)
            # One audit row per rule, each naming its rule, so the row's
            # history says which rule renamed it (and from what) and which
            # set its category (#1484).
            for rule in shaped.tagged_by:
                tagged.setdefault(rule.id, []).append(tx)
            if shaped.rename_rule_id is not None:
                audit.record(
                    session,
                    actor_token_id=None,
                    action="transaction.rename",
                    entity_type="transaction",
                    entity_id=tx.id,
                    after={
                        "payee": payee_name,
                        "renamed_from": bank_payee,
                        "source": "rule",
                        "stage": "import",
                        "rule_id": str(shaped.rename_rule_id),
                    },
                )
            if rule_category and shaped.categorize_rule_id is not None:
                audit.record(
                    session,
                    actor_token_id=None,
                    action="transaction.categorize",
                    entity_type="transaction",
                    entity_id=tx.id,
                    after={
                        "category": category.path,
                        "source": "rule",
                        "stage": "import",
                        "rule_id": str(shaped.categorize_rule_id),
                    },
                )
        if from_memory or defaulted:
            # Same audit shape as the categorization pass — the accept/correct
            # corpus and the row's category_source and history stay uniform. The
            # loan default is automation too, never a person's choice
            # (``hand_entries._category_choice`` reads this record). ``basis``
            # says why, for the row's history (#1484).
            audit.record(
                session,
                actor_token_id=None,
                action="transaction.categorize",
                entity_type="transaction",
                entity_id=tx.id,
                after={
                    "category": category.path,
                    "source": "deterministic",
                    "basis": "loan_payment" if defaulted else "payee_history",
                    "stage": "import",
                },
            )
        if posted_twin is not None and voided_pending is not None:
            from purser import voids

            voids.close_posted(session, voided_pending, pending=posted_twin, posted=tx)
        elif posted_twin is not None and vanished:
            _succeed_vanished(session, posted_twin, posted=tx)
        elif posted_twin is not None and reconcile.void_pending(
            session,
            posted_twin,
            successor=tx,
            account_id=account.id,
            linked_transfer=(linked[posted_twin.id].transfer if posted_twin.id in linked else None),
            identity_moved=True,
            staged=same_hash_stage,
        ):
            stats["voided_pendings"] += 1
        if tx.id in same_hash_stage:
            reconcile.finish_feed_post(session, tx)
        if taking_over is not None:
            from purser.holdings import cash as trade_cash

            trade_cash.hand_over(session, account, taking_over, tx)
            stats["linked_trade_cash"] += 1
        # A purge with --include-corrections kept this bank line's void by
        # its hash (decision 174): the re-landed row is voided again.
        from purser import voids

        if not stage_posted and voids.reapply_on_import(session, tx, account):
            stats["voids_reapplied"] = stats.get("voids_reapplied", 0) + 1
        if investment is not None:
            _count(investment, "rows_imported")
        if investment is not None and sf_tx.get("x-unmapped"):
            block_skipped = investment["skipped"]
            reason = str(sf_tx["x-unmapped"])
            block_skipped[reason] = block_skipped.get(reason, 0) + 1
        stats["imported"] += 1
    return stats


def record_movements(
    session: Session,
    raw_fetch: RawFetch,
    sf_account: dict[str, Any],
    account: Account,
    investment: dict[str, Any] | None,
) -> None:
    """Record the share movements one account's rows state (#688 slice 2),
    once each, before (and whether or not) its cash rows land: a movement is
    a provider-stated fact with no ledger effect, so it never waits. Rows
    before the account's ``feed_start`` are not the feed's."""
    for sf_tx in sf_account.get("transactions") or []:
        spec = sf_tx.get("movement") if isinstance(sf_tx, dict) else None
        if not isinstance(spec, dict):
            continue
        if account.feed_start is not None and _tx_date(sf_tx).date() < account.feed_start:
            continue
        outcome = movements.record(session, account=account, raw_fetch=raw_fetch, spec=spec)
        if investment is None or outcome != movements.CREATED:
            continue
        _count(investment, "cancels" if spec.get("kind") == movements.CANCEL else "movements")


def _is_open_pending_on(
    session: Session, tx_id: uuid.UUID, *, status: str, origin: str, account: Account
) -> bool:
    """An import pending still open on ``account`` — the only holder of a
    posted row's identity that the posted row may take over (#282)."""
    if status != "pending" or origin != "import":
        return False
    return (
        session.execute(
            select(Posting.id)
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .where(
                Posting.transaction_id == tx_id,
                Posting.account_id == account.id,
                lineage.own_bank_leg_clause(),
            )
        ).first()
        is not None
    )


def _masked_duplicates(
    session: Session,
    account: Account,
    tx_date: date,
    amount: Decimal,
    description: str,
) -> dict[uuid.UUID, Transaction]:
    """Ledger rows whose descriptions match the incoming one under
    digit-masking (issue #171, decision 44), oldest first. Deterministic and
    same-source: same account, same date, same real-leg amount, feed-origin
    only, ANY status — a voided merge leg still squats the identity.
    """
    candidates = session.execute(
        select(Transaction)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == account.id,
            lineage.own_bank_leg_clause(),
            Posting.amount == amount,
            Transaction.date == tx_date,
            Transaction.origin == "import",
            Transaction.source_fetch_id.is_not(None),
            Transaction.content_hash.is_not(None),
        )
        .order_by(Transaction.created_at, Transaction.id)
    ).scalars()
    return {
        candidate.id: candidate
        for candidate in candidates
        if core.masked_variant(description, candidate.description or "")
    }


def _pending_posted_masked(
    session: Session,
    account: Account,
    matches: dict[uuid.UUID, Transaction],
    *,
    listing: "_PayloadListing",
    answered: set[uuid.UUID],
    linked: dict[uuid.UUID, reconcile.LinkedReceipt],
    converted: Collection[uuid.UUID],
) -> tuple[uuid.UUID | None, "TransactionVoid | None", bool]:
    """The pending among ``matches`` (``_masked_duplicates``) that a posted
    masked row posts, or None when the row only repeats one the ledger has
    (#1595).

    The copies are counted one for one. A bank line the ledger holds as
    posted, or inside a transfer, and that the payload does not list as
    posted under its own identity, answers for one copy per import
    (``answered``). A pending in a transfer that still waits for its bank
    posting (``linked``, extended here, and ``converted``) is returned: the
    copy is that posting. A copy left over is another pending's: the oldest
    open one's, else the oldest a person voided, with that void (decision
    174), or the bank dropped (True). A pending the payload lists under its
    own identity is another line."""
    from purser import voids

    left = [
        row
        for row in matches.values()
        if row.id not in answered and row.content_hash not in listing.posted
    ]
    for row in left:
        if row.status == "posted" and row.id not in converted:
            answered.add(row.id)
            return None, None, False
    held = {row.id: row.superseded_by for row in left if row.superseded_by is not None}
    if held:
        linked.update(reconcile.linked_pendings(session, [account.id], receipt_ids=held.keys()))
    # A pending the payload lists as pending is another line, inside a
    # transfer (stored void, or posted by hand) as outside one.
    left = [
        row
        for row in left
        if row.content_hash not in listing.pending
        or not (row.status == "pending" or row.id in linked or row.id in converted)
    ]
    for row in left:
        if row.id in linked or row.status == "posted":
            answered.add(row.id)
            return row.id, None, False
    if held:
        # A pending whose posted row matches too, or is listed as posted, is
        # that one line: the posted row accounts for it.
        accounted = {
            tx_id
            for tx_id, tx_hash in session.execute(
                select(Transaction.id, Transaction.content_hash).where(
                    id_in(Transaction.id, set(held.values()))
                )
            )
            if tx_id in matches or tx_hash in listing.posted
        }
        for row in left:
            if row.id in held and held[row.id] not in accounted:
                answered.add(row.id)
                return None, None, False
    for row in left:
        if row.status == "pending":
            return row.id, None, False
    for row in left:
        if row.superseded_by is None and row.content_hash not in listing.identities:
            if (void := voids.pending_void_of(session, row.id, account.id)) is not None:
                return row.id, void, False
            if _vanished(session, row.id, account):
                return row.id, None, True
    return None, None, False


def _vanished(session: Session, tx_id: uuid.UUID, account: Account) -> bool:
    """Whether ``tx_id`` is a pending on ``account`` that was voided because
    the bank stopped listing it, and that no posted row has succeeded."""
    return (
        session.execute(
            select(Transaction.id)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .join(Event, Event.entity_id == Transaction.id)
            .where(
                Transaction.id == tx_id,
                Transaction.status == "void",
                Transaction.superseded_by.is_(None),
                Posting.account_id == account.id,
                lineage.own_bank_leg_clause(),
                Event.type == "pending.vanished",
            )
        ).first()
        is not None
    )


def _succeed_vanished(session: Session, pending: Transaction, *, posted: Transaction) -> None:
    """The bank posted a pending it had dropped (#1595). The pending stays
    voided and points at the posted row, which has its stable id (so its memo
    too) and takes what a person set on it. Its bill was released when it
    vanished, and the matching pass meets the posted row as a new one."""
    from purser import replacement

    replacement.take(session, entry=pending, bank_row=posted)
    pending.superseded_by = posted.id
    session.flush()
    audit.record(
        session,
        actor_token_id=None,
        action="transaction.void",
        entity_type="transaction",
        entity_id=pending.id,
        before={"status": "void"},
        after={
            "status": "void",
            "reason": "pending_posted",
            "superseded_by": str(posted.id),
            "identity_moved": True,
        },
    )


@dataclass(frozen=True)
class _PayloadListing:
    """What one account's payload lists, as the re-description guard reads it
    (#331, decision 74)."""

    identities: frozenset[str]  # every row's stored identity (``_row_hashes``)
    pending: frozenset[str]  # the identities it lists as pending
    posted: frozenset[str]  # and as posted
    # Every row's mirror identity (``_mirror_hashes``): an original
    # the bank re-sends with its sign flipped is still listed (#638).
    mirrors: frozenset[str]
    # Descriptions by (date, ledger amount): a masked re-delivery (decision 44)
    # still lists its original, under a description the hash cannot see.
    descriptions: dict[tuple[date, Decimal], list[str]]

    @classmethod
    def of(
        cls,
        transactions: list[dict[str, Any]],
        hashes: list[str],
        *,
        invert: bool,
        mirrors: list[str | None],
    ) -> "_PayloadListing":
        descriptions: dict[tuple[date, Decimal], list[str]] = {}
        for sf_tx in transactions:
            amount = Decimal(str(sf_tx["amount"]))
            key = (_tx_date(sf_tx).date(), -amount if invert else amount)
            descriptions.setdefault(key, []).append(str(sf_tx.get("description") or ""))
        return cls(
            identities=frozenset(hashes),
            pending=frozenset(
                tx_hash
                for sf_tx, tx_hash in zip(transactions, hashes, strict=True)
                if sf_tx.get("pending")
            ),
            posted=frozenset(
                tx_hash
                for sf_tx, tx_hash in zip(transactions, hashes, strict=True)
                if not sf_tx.get("pending")
            ),
            mirrors=frozenset(m for m in mirrors if m is not None),
            descriptions=descriptions,
        )

    def still_lists(self, row: Transaction, amount: Decimal) -> bool:
        """The payload still lists ledger row ``row`` (posting ``amount``):
        under its own identity, with its sign flipped (#638: the bank re-sends
        it, so a row beside it is no re-description of it), or as a masked
        re-delivery of it."""
        return row.content_hash in self.mirrors or self.lists(row, amount)

    def lists(self, row: Transaction, amount: Decimal) -> bool:
        """The payload lists ``row`` under its own identity or as a masked
        copy of it, pending or posted."""
        return row.content_hash in self.identities or any(
            core.masked_variant(listed, row.description or "")
            for listed in self.descriptions.get((row.date, amount), [])
        )


def _redescribed_original(
    session: Session,
    raw_fetch: RawFetch,
    account: Account,
    *,
    tx_date: date,
    amount: Decimal,
    description: str,
    listing: _PayloadListing,
    replaced: set[uuid.UUID],
    staged: Collection[uuid.UUID] | None = None,
) -> Transaction | None:
    """The posted feed row that a new posted tail row re-describes, or None
    (#331, decision 74).

    A posted row in a fetch's tail that no ledger row holds by identity is
    either a late-posted row the bank never listed before, or a row the bank
    has since re-described: the content hash includes the description, so a
    new description is a new identity. It is the second when the account
    already holds a posted feed row from an EARLIER fetch with the same date
    and exact ledger amount, a different ``normalize_payee`` description, and
    an identity this payload no longer lists. The bank lists the new row in
    its place. A row next to an original the bank still lists is a distinct
    late row, and each original stands in for one re-described row per import
    (``replaced``).

    The row is kept, never skipped, when an open pending could take it as its
    posted successor (``_pending_may_take``): #282's pairing must still see it.
    """
    normalized = core.normalize_payee(description)
    candidates = session.execute(
        select(Transaction)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == account.id,
            lineage.own_bank_leg_clause(),
            Posting.amount == amount,
            Transaction.date == tx_date,
            Transaction.status == "posted",
            Transaction.origin == "import",
            Transaction.source_fetch_id.is_not(None),
            Transaction.source_fetch_id != raw_fetch.id,
            Transaction.content_hash.is_not(None),
        )
        .order_by(Transaction.created_at, Transaction.id)
    ).scalars()
    original = next(
        (
            candidate
            for candidate in candidates
            if candidate.id not in replaced
            and core.normalize_payee(candidate.description or "") != normalized
            and not listing.still_lists(candidate, amount)
        ),
        None,
    )
    if original is None or _pending_may_take(
        session, account, tx_date=tx_date, amount=amount, listing=listing, staged=staged
    ):
        return None
    return original


def _pending_may_take(
    session: Session,
    account: Account,
    *,
    tx_date: date,
    amount: Decimal,
    listing: _PayloadListing,
    staged: Collection[uuid.UUID] | None = None,
) -> bool:
    """An open import pending on ``account`` that the reconciler may pair with
    a posted row dated ``tx_date`` for ``amount`` (#282): the same amount,
    dated within ``PENDING_MATCH_WINDOW_DAYS`` either way, and not listed by
    this payload. A pending the payload lists, masked or not, has its own row
    there: it stays open while that row is pending, and that row succeeds it
    once posted."""
    window = timedelta(days=reconcile.PENDING_MATCH_WINDOW_DAYS)
    pendings = session.execute(
        select(Transaction)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == account.id,
            lineage.own_bank_leg_clause(),
            Posting.amount == amount,
            Transaction.status == "pending",
            *([Transaction.id.not_in(staged)] if staged else []),
            Transaction.origin == "import",
            Transaction.date >= tx_date - window,
            Transaction.date <= tx_date + window,
        )
    ).scalars()
    return any(not listing.lists(row, amount) for row in pendings)


def _current_pending_hashes(
    payload: dict[str, Any], external_id: str, provider: Provider | None = None
) -> set[str]:
    """Identities the payload still lists as pending — the same per-row hashes
    the import loop stored, occurrence ordinals included (decision 68)."""
    hashes: set[str] = set()
    for sf_account in payload.get("accounts", []):
        if sf_account["id"] != external_id:
            continue
        transactions = sf_account.get("transactions", [])
        for sf_tx, tx_hash in zip(transactions, _row_hashes(sf_account, provider), strict=True):
            if bool(sf_tx.get("pending")):
                hashes.add(tx_hash)
    return hashes


def _reconcile_vanished_pendings(
    session: Session,
    payload: dict[str, Any],
    mapped: dict[str, Account],
    window_start: date,
    provider: Provider | None = None,
    *,
    raw_fetch_id: uuid.UUID,
    masked_pending_ids: set[uuid.UUID],
    staged: dict[uuid.UUID, Transaction] | None = None,
) -> int:
    """Void import pendings that vanished from the feed (DESIGN §4). The
    per-account lifecycle logic lives in ``purser.feed.reconcile``; here we
    only supply the still-present pending hashes computed from the SimpleFIN
    payload shape."""
    voided = 0
    for external_id, account in mapped.items():
        still_pending = _current_pending_hashes(payload, external_id, provider)
        voided += reconcile.reconcile_vanished_pendings(
            session,
            account=account,
            still_pending_hashes=still_pending,
            window_start=window_start,
            raw_fetch_id=raw_fetch_id,
            masked_pending_ids=masked_pending_ids,
            staged=staged,
        )
    return voided
