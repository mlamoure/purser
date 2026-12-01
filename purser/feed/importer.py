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
hash is taken again and the next run skips it as usual.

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
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import audit, balances, ledger
from purser import rules as rules_service
from purser.core import ledger as core
from purser.feed import envelope, movements, opening_cash, providers, reconcile, sign_changes
from purser.feed.providers import Provider
from purser.feed.providers import plaid as plaid_provider
from purser.feed.providers import simplefin as simplefin_provider
from purser.feed.providers.plaid import HOLDINGS_MISSING
from purser.logging import get_logger
from purser.models import Account, Position, PositionEvent, Posting, RawFetch, Transaction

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
    session: Session, *, payee_name: str | None, income: bool
) -> tuple[Account, bool]:
    """Deterministic categorization at import time (DESIGN §11): rows are
    BORN categorized when the payee's accepted history already knows the
    answer — no posted-row correction ever needed. Returns (category,
    from_memory)."""
    if payee_name:
        # Function-local import: categorize imports this module's constants.
        from purser import categorize

        payee = ledger.resolve_payee(session, payee_name)
        remembered = categorize.payee_memory(session, payee.id)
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
    ledger rows and records no holdings snapshot and no balance valuation.
    Those describe the moment the fetch was made, which the live import
    already recorded, and ``_record_balance_valuation`` compares a fetch's
    balance with the account's LATEST valuation, so replaying an old fetch
    would insert its old balance again as a new historical valuation (#328).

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
    # Lock order is account before watermark (decision 88, #413): the
    # connection's accounts are locked here, in id order, before anything
    # below marks the balance watermark, so holdings_source and the manual
    # period are read and ended under the same lock a source switch takes.
    from purser.holdings import projection

    projection.lock_accounts(
        session,
        session.execute(
            select(Account.id).where(Account.connection_id == raw_fetch.connection_id)
        ).scalars(),
    )
    # One load per fetch: rules number in the tens and the narrative columns
    # need decrypting, so this must not be per-row (#174, decision 46).
    active_rules = rules_service.load_active(session)

    # A Plaid fetch's investment transactions (#688 slice 2): what the call
    # answered, and what this import did with them, reported only for such a
    # fetch, so every other import answers exactly as before.
    investment = _investment_block(payload)
    ambiguous = envelope.duplicate_account_ids(payload)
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
        decision = None
        if investment is not None:
            # A Plaid fetch (#688 slice 2): the day's holdings set first, so
            # the opening cash a history sets reads the set this fetch
            # stored; then the share movements, which never wait; then what
            # to do with the account's cash rows.
            if not replay and not sf_account.get(HOLDINGS_MISSING):
                _holdings_into(stats, _import_holdings(session, raw_fetch, sf_account, account))
                _record_balance_valuation(session, raw_fetch, sf_account, account)
                held_first = True
            if account.holdings_source == "manual":
                _hand_tracked_feed_start(session, account)
            else:
                _feed_holdings_feed_start(session, account)
                record_movements(session, raw_fetch, sf_account, account, investment)
            decision = _investment_decision(session, raw_fetch, sf_account, account, investment)
        rows_account = sf_account
        if decision is not None and decision.action == opening_cash.WAIT:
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
            investment=investment,
        )
        if decision is not None and investment is not None:
            _settle_investment(
                session, raw_fetch, sf_account, account, decision, investment, active_rules
            )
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
        # Point-in-time facts the live import already recorded (#328); none
        # from an account a provider listed without its holdings (#688).
        if not replay and not held_first and not sf_account.get(HOLDINGS_MISSING):
            _holdings_into(stats, _import_holdings(session, raw_fetch, sf_account, account))
            _record_balance_valuation(session, raw_fetch, sf_account, account)

    if window_start is not None:
        stats["voided_pendings"] += _reconcile_vanished_pendings(
            session, payload, mapped, window_start, providers.of_fetch(raw_fetch)
        )

    # A row that is exactly and only the other side of a split's unbacked
    # [Account] line is attached to it (decision 180): after the pending
    # reconciliation hands merged pendings on, BEFORE the transfer pass (the
    # person's split line wins over the name-signal heuristic) and before
    # the caller's drift check and true-up, which so never see it counted
    # twice. Function-local, like every service import of the feed layer.
    from purser import split_backing

    # Reported only when something was attached, so an import that attaches
    # nothing answers exactly as before (the seam characterisation, #688).
    attached = split_backing.attach_arrivals(session)
    if attached:
        stats["split_backing_attached"] = attached

    # Deterministic transfer pass AFTER reconciliation: absorb late-arriving
    # counterparts into existing transfers, then auto-link signal pairs
    # (DESIGN §5). Function-local import keeps the feed layer decoupled.
    from purser import transfers

    stats.update(transfers.auto_link_pass(session))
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
    # What the attach step left (several exact rows, a transfer candidate,
    # one day's rows summing to a line) becomes split_backing cards.
    split_backing.sync_cards(session)
    if investment is not None:
        # The attach step and the transfer pass may have voided or merged a
        # row an opening cash absorbs: it follows before the caller's
        # true-up reads the postings (#688 slice 2, #627). This import holds
        # these accounts' locks.
        for account in mapped.values():
            if opening_cash.get(session, account.id) is not None:
                moved = opening_cash.reseat(session, account.id, skip_locked=False)
                if moved is not None:
                    investment.setdefault("opening_cash", []).append(
                        {
                            "account_id": moved["account_id"],
                            "amount": moved["amount"],
                            "date": moved["entry_date"],
                            **(
                                {"reconciliation_affected": True}
                                if moved.get("reconciliation_affected")
                                else {}
                            ),
                        }
                    )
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
    """The running record of a Plaid fetch's investment transactions, or None
    for any other fetch (and a Plaid fetch that made no such call)."""
    for connection in payload.get("connections") or []:
        if isinstance(connection, dict) and isinstance(
            connection.get(plaid_provider.HISTORY), dict
        ):
            return {"call": dict(connection[plaid_provider.HISTORY]), "counts": {}, "skipped": {}}
    return None


def _count(block: dict[str, Any], key: str, n: int = 1) -> None:
    if n:
        block["counts"][key] = block["counts"].get(key, 0) + n


def _investment_decision(
    session: Session,
    raw_fetch: RawFetch,
    sf_account: dict[str, Any],
    account: Account,
    block: dict[str, Any],
) -> "opening_cash.Decision | None":
    """What this import does with one account's investment transactions (the
    opening cash's rules, ``purser.feed.opening_cash``); None when the fetch
    carries none for it."""
    from purser import appsettings

    for reason, n in (sf_account.get(plaid_provider.SKIPPED_ROWS) or {}).items():
        block["skipped"][reason] = block["skipped"].get(reason, 0) + int(n)
    unbooked = sum(
        1
        for row in sf_account.get("transactions") or []
        if row.get("x-unmapped") == plaid_provider.SKIP_OTHER_CURRENCY
    ) + int(
        (sf_account.get(plaid_provider.SKIPPED_ROWS) or {}).get(
            plaid_provider.SKIP_OTHER_CURRENCY, 0
        )
    )
    if unbooked:
        # Cash in another currency is never booked as the account's: a
        # note on the account (feed_status, Connections), not only a count.
        block.setdefault("other_currency", {})[str(account.id)] = unbooked
    unreadable = int(
        (sf_account.get(plaid_provider.SKIPPED_ROWS) or {}).get(plaid_provider.SKIP_UNREADABLE, 0)
    )
    if unreadable:
        # Rows with a field Purser cannot read were skipped one by one (the
        # rest imported): a note on the account, as above.
        block.setdefault("unreadable", {})[str(account.id)] = unreadable
    rows = sf_account.get("transactions") or []
    if not rows:
        return None
    if not any(Decimal(str(row.get("amount") or 0)) != 0 for row in rows):
        # Share movements only: nothing to move the account's cash.
        return opening_cash.Decision(opening_cash.PLAIN, "no_cash_rows")
    decision = opening_cash.decide(
        session,
        account=account,
        sf_account=sf_account,
        raw_fetch=raw_fetch,
        stale_days=appsettings.effective().feed_stale_days,
    )
    if decision.action == opening_cash.WAIT:
        _count(block, "rows_waiting", len(rows))
        block.setdefault("waiting", []).append(
            {
                "account_id": str(account.id),
                "reason": decision.reason,
                "rows": len(rows),
                # Only the institution can change it: a standing note, not
                # a Needs attention item (decision 183).
                **({"standing": True} if decision.reason in opening_cash.STANDING_REASONS else {}),
                **decision.facts,
            }
        )
    return decision


AUTOMATIC_FEED_START = "plaid_hand_tracked"


def _feed_holdings_feed_start(session: Session, account: Account) -> None:
    """An account switched back to feed holdings (#688 slice 2): a feed
    start Purser set automatically while it was hand-tracked is cleared
    (audited), so the account lands like any feed-holdings account, with its
    whole history from the archive. A date a person chose stays."""
    if account.feed_start is None:
        return
    from purser.models import AuditLog

    # The write that set the feed start as it is now: the newest account
    # update whose feed start changed.
    setter: dict[str, Any] = {}
    for before_after in session.execute(
        select(AuditLog.before_after)
        .where(
            AuditLog.entity_type == "account",
            AuditLog.entity_id == account.id,
            AuditLog.action == "account.update",
        )
        .order_by(AuditLog.at.desc(), AuditLog.id.desc())
        .limit(50)
    ).scalars():
        after = (before_after or {}).get("after") or {}
        before_row = (before_after or {}).get("before") or {}
        if "feed_start" in after and before_row.get("feed_start") != after.get("feed_start"):
            setter = after
            break
    if (
        setter.get("reason") != AUTOMATIC_FEED_START
        or setter.get("feed_start") != account.feed_start.isoformat()
    ):
        return
    before = account.feed_start
    account.feed_start = None
    session.flush()
    audit.record(
        session,
        actor_token_id=None,
        action="account.update",
        entity_type="account",
        entity_id=account.id,
        before={"feed_start": before.isoformat()},
        after={"feed_start": None, "reason": "plaid_feed_holdings"},
    )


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


def _settle_investment(
    session: Session,
    raw_fetch: RawFetch,
    sf_account: dict[str, Any],
    account: Account,
    decision: "opening_cash.Decision",
    block: dict[str, Any],
    active_rules: list[rules_service.LoadedRule],
) -> None:
    """After an account's rows are in: set its opening cash when this is the
    import its history arrived with (every row the archive holds for it
    first), else let it follow the rows."""
    if decision.action == opening_cash.LAND:
        archived = import_archive(
            session, raw_fetch, account, str(sf_account["id"]), block, active_rules
        )
        landed = opening_cash.land(session, account=account, decision=decision, raw_fetch=raw_fetch)
        if archived:
            landed["archived_rows"] = archived
        block.setdefault("opening_cash", []).append(landed)
        # Ask Plaid for the whole window once more: the next sync's answer
        # is the first since these rows landed (#688 slice 2, D2).
        from purser.feed import plaid_link

        if raw_fetch.connection_id is not None:
            plaid_link.ask_whole_window_once(session, raw_fetch.connection_id)
    elif decision.action == opening_cash.LANDED:
        changed = opening_cash.reseat(session, account.id, skip_locked=False)
        if changed is not None:
            block.setdefault("opening_cash", []).append(
                {
                    "account_id": changed["account_id"],
                    "amount": changed["amount"],
                    "date": changed["entry_date"],
                    **(
                        {"reconciliation_affected": True}
                        if changed.get("reconciliation_affected")
                        else {}
                    ),
                }
            )
    elif decision.reason and decision.action == opening_cash.PLAIN:
        block.setdefault("plain", {})
        block["plain"][decision.reason] = block["plain"].get(decision.reason, 0) + 1


def import_archive(
    session: Session,
    raw_fetch: RawFetch,
    account: Account,
    external_id: str,
    block: dict[str, Any] | None,
    active_rules: list[rules_service.LoadedRule],
) -> int:
    """Import ``account``'s rows (and record its movements) from every earlier
    archived Plaid fetch of its connection whose investment-transactions
    answer was whole, newest first, so rows that waited, and rows older than
    the window Purser still asks for, all land with the account (#688 slice
    2, D2). Idempotent (Plaid's ids are the identities). No answer stands for
    another: a row an older answer listed and a later one no longer lists is
    brought in too, as Purser never removes a row its feed stops listing
    (SimpleFIN's posted rows likewise). It reads every such fetch once, at
    landing (and when a feed start moves earlier). Returns the cash rows it
    imported."""
    from purser.feed.providers import plaid as plaid_prov

    imported = 0
    for archived in session.execute(
        select(RawFetch)
        .where(
            RawFetch.connection_id == raw_fetch.connection_id,
            RawFetch.source == plaid_prov.NAME,
            RawFetch.id != raw_fetch.id,
            RawFetch.fetched_at <= raw_fetch.fetched_at,
        )
        .order_by(RawFetch.fetched_at.desc(), RawFetch.id.desc())
    ).scalars():
        payload = envelope.load(archived)
        info = _history_of(payload)
        if info.get("status") != plaid_prov.LISTED:
            continue
        sf_account = next(
            (a for a in payload.get("accounts") or [] if a.get("id") == external_id), None
        )
        if not sf_account or not sf_account.get("transactions"):
            continue
        if account.holdings_source != "manual":
            record_movements(session, archived, sf_account, account, block)
        result = _import_account(
            session,
            archived,
            sf_account,
            account,
            active_rules,
            tail_before=archived.fetched_at.date(),
            redescribed=[],
            sign_changed=[],
            investment=block,
        )
        imported += result["imported"]
    return imported


def feed_start_moved_earlier(session: Session, account: Account) -> int:
    """A Plaid account's feed start moved earlier (#688 slice 2): import its
    rows from the archive back to the new date, and ask Plaid for the whole
    window once more. Only where its cash rows land now (a hand-tracked
    account, or one whose opening cash is set); an account whose cash waits
    takes them all when it lands. Returns the rows imported."""
    from purser.feed import plaid_link
    from purser.feed.providers import plaid as plaid_prov
    from purser.models import Connection

    if account.connection_id is None or account.external_id is None:
        return 0
    connection = session.get(Connection, account.connection_id)
    if connection is None or connection.provider != plaid_prov.NAME:
        return 0
    from purser.holdings import projection

    projection.lock_account(session, account.id)
    plaid_link.ask_whole_window_once(session, account.connection_id)
    if account.holdings_source != "manual" and opening_cash.get(session, account.id) is None:
        return 0
    imported = import_held_cash(session, account)
    opening_cash.reseat(session, account.id, skip_locked=False)
    return imported


def import_one_row(session: Session, account: Account, movement: Any) -> int:
    """Import the one cash row a resolved cancellation held (#688 slice 2),
    from the fetch its movement came in, through the ordinary idempotent
    import. The caller holds the account's lock."""
    archived = session.get(RawFetch, movement.raw_fetch_id)
    if archived is None or account.external_id is None:
        return 0
    payload = envelope.load(archived)
    sf_account = next(
        (a for a in payload.get("accounts") or [] if a.get("id") == account.external_id), None
    )
    if not sf_account:
        return 0
    provider = providers.of_fetch(archived)
    rows = sf_account.get("transactions") or []
    picked = [
        row
        for row, identity in zip(rows, _row_hashes(sf_account, provider), strict=True)
        if identity == movement.cash_identity
    ]
    if not picked:
        return 0
    return int(
        _import_account(
            session,
            archived,
            {**sf_account, "transactions": picked},
            account,
            rules_service.load_active(session),
            tail_before=archived.fetched_at.date(),
            redescribed=[],
            sign_changed=[],
        )["imported"]
    )


def import_held_cash(session: Session, account: Account) -> int:
    """Import an account's cash rows the archive holds that are not in the
    ledger yet (a cancellation a person just resolved): the newest Plaid
    fetch and every older whole one, through the ordinary idempotent import.
    The caller holds the account's lock."""
    from purser.feed.service import latest_sync_fetch

    if account.connection_id is None or account.external_id is None:
        return 0
    latest = latest_sync_fetch(session, account.connection_id)
    if latest is None:
        return 0
    rules = rules_service.load_active(session)
    payload = envelope.load(latest)
    imported = 0
    sf_account = next(
        (a for a in payload.get("accounts") or [] if a.get("id") == account.external_id), None
    )
    if sf_account and sf_account.get("transactions"):
        imported += _import_account(
            session,
            latest,
            sf_account,
            account,
            rules,
            tail_before=latest.fetched_at.date(),
            redescribed=[],
            sign_changed=[],
        )["imported"]
    return imported + import_archive(session, latest, account, account.external_id, None, rules)


def _history_of(payload: dict[str, Any]) -> dict[str, Any]:
    """What a Plaid fetch's investment-transactions answer was (its account
    set's connection entry), or nothing for a fetch that made no such call."""
    for connection in payload.get("connections") or []:
        if isinstance(connection, dict) and isinstance(
            connection.get(plaid_provider.HISTORY), dict
        ):
            return dict(connection[plaid_provider.HISTORY])
    return {}


def _investment_summary(block: dict[str, Any]) -> dict[str, Any]:
    """What the sync result and its audit row say about the investment
    transactions: the call's status, window and total, then only what is
    nonzero."""
    out: dict[str, Any] = {k: v for k, v in block["call"].items() if v is not None}
    out.update({k: v for k, v in block["counts"].items() if v})
    for key in ("skipped", "plain", "other_currency", "unreadable"):
        if block.get(key):
            out[key] = block[key]
    for key in ("waiting", "opening_cash"):
        if block.get(key):
            out[key] = block[key]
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


def holding_symbol(holding: dict[str, Any]) -> str:
    return str(holding.get("symbol") or holding.get("description") or "UNKNOWN")


def feed_holding(holding: dict[str, Any]) -> FeedHolding:
    """A missing, empty or zero-like (falsy) figure is stored as NULL."""
    return FeedHolding(
        symbol=holding_symbol(holding),
        quantity=Decimal(str(holding["shares"])) if holding.get("shares") else None,
        cost_basis=Decimal(str(holding["cost_basis"])) if holding.get("cost_basis") else None,
        market_value=Decimal(str(holding["market_value"])) if holding.get("market_value") else None,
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
    as_of = raw_fetch.fetched_at.date()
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
        stored = feed_holding(holding)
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


def _record_balance_valuation(
    session: Session,
    raw_fetch: RawFetch,
    sf_account: dict[str, Any],
    account: Account,
) -> None:
    """SimpleFIN-synced loans are valued by their reported balance (DESIGN §8:
    'SimpleFIN-synced or manual valuations'). A feed-mapped hand-valued asset
    (property) is a ledger (decision 113): when the reported balance differs
    from its balance on the fetch's ledger day, a value change for the
    difference moves it there."""
    from purser import assets, clock, reconciliation
    from purser.models import Valuation
    from purser.networth import VALUATION_NEWEST_FIRST, VALUATION_TYPES

    if account.type in assets.ASSET_TYPES and sf_account.get("balance") is not None:
        if account.closed_at is not None:
            return
        reported = core.quantize(Decimal(str(sf_account["balance"])))
        on = clock.ledger_date(raw_fetch.fetched_at)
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
                note="Balance the bank reported",
                origin=core.Origin.IMPORT,
                today=max(on, clock.ledger_today()),
                lock=False,
            )
        return
    if account.type not in VALUATION_TYPES or sf_account.get("balance") is None:
        return
    value = Decimal(str(sf_account["balance"]))
    as_of = raw_fetch.fetched_at.date()
    latest = session.execute(
        select(Valuation.value)
        .where(Valuation.account_id == account.id)
        .order_by(*VALUATION_NEWEST_FIRST)
        .limit(1)
    ).scalar_one_or_none()
    if latest is not None and Decimal(latest) == value:
        return
    session.add(Valuation(account_id=account.id, as_of=as_of, value=value, source="api"))
    balances.mark_dirty(session, as_of, networth_only=True)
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
    investment: dict[str, Any] | None = None,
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
    replaced: set[uuid.UUID] = set()  # originals already matched to a re-described row
    for sf_tx, tx_hash, mirror_hash in zip(transactions, hashes, mirrors, strict=True):
        tx_date = _tx_date(sf_tx).date()
        # A provider that states its own row id (Plaid, #688 slice 2): the
        # content heuristics below (masked references, re-description) exist
        # because a content identity changes with the text; an id does not.
        stated_id = bool(sf_tx.get("identity"))
        movement = sf_tx.get("movement") if isinstance(sf_tx.get("movement"), dict) else None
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
        held: movements.HeldCash | None = None
        if (
            movement is not None
            and movement.get("kind") == movements.CANCEL
            and account.holdings_source != "manual"
        ):
            # A cancellation's cash imports only once its cancellation is
            # resolved (the automatic rule, or a person's resolution);
            # nothing is guessed (#688 slice 2). The movement pass recorded
            # it before this loop runs. A hand-tracked account records no
            # movements: its trades are the person's position events, and a
            # cancel's cash is an ordinary row there, as from any feed.
            held = movements.cancel_cash(session, movement)
            if not held.import_it:
                if investment is not None:
                    _count(investment, "cash_held")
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
            select(Transaction.id, Transaction.status, Transaction.origin).where(
                Transaction.content_hash == tx_hash
            )
        ).one_or_none()
        posted_twin: Transaction | None = None
        voided_pending = None
        if holder is not None:
            from purser import voids

            if not is_pending and holder.status == core.Status.VOID.value:
                # A pending a person voided never holds back its posted form
                # (decision 174): the posted row takes the identity over as
                # from an open pending (#282, decision 70), and the void is
                # closed as posted below.
                voided_pending = voids.pending_void_of(session, holder.id, account.id)
            if voided_pending is None and (
                is_pending
                or not _is_open_pending_on(
                    session, holder.id, status=holder.status, origin=holder.origin, account=account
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
            posted_twin.content_hash = None
            session.flush()  # release the unique index before the posted row claims it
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

        if (
            not stated_id
            and posted_twin is None
            and _is_masked_duplicate(session, account, tx_date, amount, description)
        ):
            # Same-source masked-reference dedup (issue #171, decision 44):
            # the provider re-delivered this row with its reference digits
            # masked, so the content hash missed. Runs on the post-invert
            # amount — candidates are ledger rows.
            stats["skipped_masked_duplicate"] += 1
            continue

        if not stated_id and posted_twin is None and not is_pending and tx_date < tail_before:
            original = _redescribed_original(
                session,
                raw_fetch,
                account,
                tx_date=tx_date,
                amount=amount,
                description=description,
                listing=listing,
                replaced=replaced,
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

        payee_name = sf_tx.get("payee") or description or None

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
        payee_name = shaped.payee_name
        rule_category = shaped.category_id

        from_memory = False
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
                    shaped = rules_service.Shaped(
                        payee_name=shaped.payee_name,
                        category_id=None,
                        applied=[r for r in shaped.applied if r != shaped.categorize_rule_id],
                    )
        provider_trade = bool(sf_tx.get(plaid_provider.TRADE)) or (held is not None and held.trade)
        if (
            rule_category is None
            and provider_trade
            and ledger.securities_trade_refusal(account) is None
        ):
            # The provider states a buy or a sale (its structured type, never
            # its wording), so the row is born a securities trade on an
            # account whose holdings come from the feed (#688 slice 2,
            # amending decision 119): a mark a person can change like any
            # category. A cancellation of one takes the same mark. A person's
            # categorize rule still comes first; an account whose holdings
            # are entered in Purser refuses the mark, as for a person.
            category = ledger.securities_account(session)
            system_leg = True
            rule_category = None
        elif rule_category is None:
            category, from_memory = category_for_new_row(
                session, payee_name=payee_name, income=amount > 0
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
        )
        if shaped.applied:
            rules_service.mark_applied(session, shaped.applied)
            audit.record(
                session,
                actor_token_id=None,
                action="transaction.categorize" if rule_category else "transaction.rename",
                entity_type="transaction",
                entity_id=tx.id,
                after={
                    "category": category.path if rule_category else None,
                    "payee": payee_name if rule_category is None else None,
                    "source": "rule",
                    "stage": "import",
                    "rule_ids": [str(r) for r in shaped.applied],
                },
            )
        if from_memory:
            # Same audit shape as the categorization pass — the accept/correct
            # corpus and the register's provenance badge stay uniform.
            audit.record(
                session,
                actor_token_id=None,
                action="transaction.categorize",
                entity_type="transaction",
                entity_id=tx.id,
                after={"category": category.path, "source": "deterministic", "stage": "import"},
            )
        if posted_twin is not None and voided_pending is not None:
            from purser import voids

            voids.close_posted(session, voided_pending, pending=posted_twin, posted=tx)
        elif posted_twin is not None and reconcile.void_pending(
            session, posted_twin, successor=tx, identity_moved=True
        ):
            stats["voided_pendings"] += 1
        if taking_over is not None:
            from purser.holdings import cash as trade_cash

            trade_cash.hand_over(session, account, taking_over, tx)
            stats["linked_trade_cash"] += 1
        # A purge with --include-corrections kept this bank line's void by
        # its hash (decision 174): the re-landed row is voided again.
        from purser import voids

        if voids.reapply_on_import(session, tx, account):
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
    before the account's ``feed_start`` are not the feed's. A cancellation
    is resolved by the automatic rule here, or recorded unresolved; the
    payload lists cancellations after every other row."""
    for sf_tx in sf_account.get("transactions") or []:
        spec = sf_tx.get("movement") if isinstance(sf_tx, dict) else None
        if not isinstance(spec, dict):
            continue
        if account.feed_start is not None and _tx_date(sf_tx).date() < account.feed_start:
            continue
        cancel = None
        if (
            spec.get("kind") == movements.CANCEL
            and movements.stored(session, str(spec["provider_id"])) is None
        ):
            cancel = movements.resolve_cancel(session, account, spec)
        outcome = movements.record(
            session, account=account, raw_fetch=raw_fetch, spec=spec, cancel=cancel
        )
        if investment is None or outcome != movements.CREATED:
            continue
        if spec.get("kind") == movements.CANCEL:
            _count(investment, "cancels" if cancel is not None else "cancels_unresolved")
        else:
            _count(investment, "movements")
            if spec.get("review"):
                _count(investment, "movements_to_review")


def _is_open_pending_on(
    session: Session, tx_id: uuid.UUID, *, status: str, origin: str, account: Account
) -> bool:
    """An import pending still open on ``account`` — the only holder of a
    posted row's identity that the posted row may take over (#282)."""
    if status != core.Status.PENDING.value or origin != core.Origin.IMPORT.value:
        return False
    return (
        session.execute(
            select(Posting.id).where(
                Posting.transaction_id == tx_id, Posting.account_id == account.id
            )
        ).first()
        is not None
    )


def _is_masked_duplicate(
    session: Session,
    account: Account,
    tx_date: date,
    amount: Decimal,
    description: str,
) -> bool:
    """A row already in the ledger whose description is the incoming one
    under digit-masking (issue #171, decision 44). Deterministic and
    same-source: same account, same date, same real-leg amount, feed-origin
    only, ANY status — a voided merge leg still squats the identity.
    """
    candidates = session.execute(
        select(Transaction)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == account.id,
            Posting.amount == amount,
            Transaction.date == tx_date,
            Transaction.origin == "import",
            Transaction.source_fetch_id.is_not(None),
            Transaction.content_hash.is_not(None),
        )
    ).scalars()
    return any(
        core.masked_variant(description, candidate.description or "") for candidate in candidates
    )


@dataclass(frozen=True)
class _PayloadListing:
    """What one account's payload lists, as the re-description guard reads it
    (#331, decision 74)."""

    identities: frozenset[str]  # every row's stored identity (``_row_hashes``)
    pending: frozenset[str]  # the identities it lists as pending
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
            mirrors=frozenset(m for m in mirrors if m is not None),
            descriptions=descriptions,
        )

    def still_lists(self, row: Transaction, amount: Decimal) -> bool:
        """The payload still lists ledger row ``row`` (posting ``amount``):
        under its own identity, with its sign flipped (#638: the bank re-sends
        it, so a row beside it is no re-description of it), or as a masked
        re-delivery of it."""
        if row.content_hash in self.identities or row.content_hash in self.mirrors:
            return True
        return any(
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
        session, account, tx_date=tx_date, amount=amount, listing=listing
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
) -> bool:
    """An open import pending on ``account`` that the reconciler may pair with
    a posted row dated ``tx_date`` for ``amount`` (#282): the same amount,
    dated within ``PENDING_MATCH_WINDOW_DAYS`` either way, and no longer listed
    as pending by this payload. A pending the payload still lists is not
    voided, so it takes no successor."""
    window = timedelta(days=reconcile.PENDING_MATCH_WINDOW_DAYS)
    identities = session.execute(
        select(Transaction.content_hash)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == account.id,
            Posting.amount == amount,
            Transaction.status == "pending",
            Transaction.origin == "import",
            Transaction.date >= tx_date - window,
            Transaction.date <= tx_date + window,
        )
    ).scalars()
    return any(identity not in listing.pending for identity in identities)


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
        )
        # A bank pending merged into a split as a backing row that posted
        # under a new identity hands its place to the posted row, so the
        # money is counted once (decision 118). Function-local, like every
        # service import of the feed layer.
        from purser import splits

        splits.carry_posted_backers(
            session,
            account=account,
            still_pending_hashes=still_pending,
            window_start=window_start,
        )
    return voided
