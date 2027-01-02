"""Feed service: connections, scheduled sync, discovery/mapping.

Raw-first: every payload lands verbatim in raw_fetches (append-only) before
the importer touches it. The ledger is a projection of this archive and is
re-derivable from it.
"""

import hashlib
import json
import uuid
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from purser import appsettings, audit, clearing, clock, crypto, inert, lineage
from purser import ledger as ledger_service
from purser.feed import (
    drift,
    envelope,
    health,
    importer,
    links,
    plaid,
    providers,
    reconcile,
    simplefin,
)
from purser.feed.providers import simplefin as simplefin_provider
from purser.ledger.errors import closed_account
from purser.logging import get_logger
from purser.models import (
    Account,
    AuditLog,
    Connection,
    IgnoredFeedAccount,
    Posting,
    RawFetch,
    Transaction,
)

log = get_logger(__name__)

FIRST_SYNC_DAYS = 88  # the first sync's reach: one 45-day page + a 44-day final window (#490)
# Re-fetch overlap so pending->posted transitions land. A sync reaches further
# back while an older pending is still open (#282, _open_pendings_start); the
# importer checks what only that reach fetched for re-described rows (#331).
RESYNC_OVERLAP_DAYS = importer.RESYNC_OVERLAP_DAYS
# Cap on backfill-style gap windows one sync will issue for a long-idle
# connection (#218) — bounds a pathological multi-year gap to a handful of
# fetches; anything older is logged as uncovered rather than silently lost.
SYNC_GAP_WINDOWS_MAX = 8  # 45-day pages (#490): the same reach as four 90-day ones

# Historical backfill (issue #126): page windows of up to 45 days
# (``simplefin.BRIDGE_PAGE_DAYS``, #490) backward from the
# first sync's start, one RawFetch per window (shares the daily fetch budget).
BACKFILL_RESERVE_FETCHES = 2  # headroom left for the scheduled sync + one manual
BACKFILL_MAX_WINDOWS_PER_RUN = 12  # cap the work (and the budget bite) per call
# This many empty windows in a row => history exhausted. Four 45-day windows
# (#490) keep the 180 days of silence two 90-day windows required.
BACKFILL_EMPTY_STREAK_STOP = 4
BACKFILL_WINDOW_OVERLAP_DAYS = 1  # 1-day overlap between windows; idempotent import eats it


# Import stats that describe a fetch's accounts, not rows: a paged sync
# reports them for its final page only (#490).
_PER_FETCH_COUNTS = frozenset({"unmapped_accounts", "skipped_ambiguous_accounts"})


class FeedError(Exception):
    pass


class FeedConflict(FeedError):
    """The request clashes with the connection's state (HTTP 409)."""


class MappingConflict(FeedConflict):
    """A bank account is already assigned, or incompatible with its destination."""


class UnableToVerify(MappingConflict):
    def __init__(self) -> None:
        super().__init__("Unable to verify this account")


def create_connection(
    session: Session,
    *,
    setup_token: str,
    actor_token_id: uuid.UUID | None,
    client: httpx.Client | None = None,
) -> Connection:
    """Claim the one-time setup token and store the access URL encrypted."""
    crypto.ensure_key()  # before the claim: claiming consumes the token
    access_url = simplefin.claim_access_url(setup_token, client=client)
    connection = Connection(
        provider=simplefin_provider.NAME, credential_enc=crypto.encrypt(access_url)
    )
    session.add(connection)
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="connection.create",
        entity_type="connection",
        entity_id=connection.id,
        after={"provider": connection.provider},  # never the URL or token
    )
    return connection


def get_connection(session: Session, connection_id: uuid.UUID) -> Connection:
    connection = session.get(Connection, connection_id)
    if connection is None:
        raise FeedError(f"connection {connection_id} not found")
    return connection


def _fetches_today(session: Session, connection_id: uuid.UUID) -> int:
    """The fetches archived in the last 24 hours: what the daily limit
    counts."""
    since = datetime.now(UTC) - timedelta(days=1)
    count: int = session.execute(
        select(func.count())
        .select_from(RawFetch)
        .where(RawFetch.connection_id == connection_id, RawFetch.fetched_at >= since)
    ).scalar_one()
    return count


def next_fetch_at(session: Session, connection_id: uuid.UUID) -> datetime | None:
    """When the day's limit is used, the moment a request is available
    again: the fetch whose leaving the rolling 24 hours brings the count
    under the limit, plus a day (#1203). ``None`` while requests remain.
    The same for every provider: it reads ``raw_fetches`` as the limit
    does."""
    since = datetime.now(UTC) - timedelta(days=1)
    window = list(
        session.scalars(
            select(RawFetch.fetched_at)
            .where(RawFetch.connection_id == connection_id, RawFetch.fetched_at >= since)
            .order_by(RawFetch.fetched_at)
        )
    )
    over = len(window) - simplefin.BRIDGE_MAX_FETCHES_PER_DAY
    if over < 0:
        return None
    return window[over] + timedelta(days=1)


def _archive_payload(
    session: Session,
    connection_id: uuid.UUID,
    payload: dict[str, Any],
    *,
    bank_link_check: bool = False,
) -> RawFetch:
    """Archive a fetched payload verbatim in raw_fetches (append-only) before
    anything interprets it. content_hash is SHA-256 over the canonical
    (sort_keys) plaintext; payload_enc is Fernet over that same string, so
    idempotency is independent of the key. Shared by sync and backfill.
    ``source`` is the connection's provider: the provider that reads the
    payload back (``envelope.load``, #688)."""
    canonical = json.dumps(payload, sort_keys=True)
    raw = RawFetch(
        connection_id=connection_id,
        source=get_connection(session, connection_id).provider,
        content_hash=hashlib.sha256(canonical.encode()).hexdigest(),
        payload_enc=crypto.encrypt(canonical),
        bank_link_check=bank_link_check,
    )
    session.add(raw)
    session.flush()
    return raw


def _open_pendings_start(session: Session, connection_id: uuid.UUID, today: date) -> date | None:
    """Where a sync's fetch must start so that every open pending on the
    connection's cash and card accounts is re-checked (#282, decision 70), not
    only those inside the resync overlap: the oldest one's date, less the
    successor tolerance, so a posted successor dated a few days before its
    pending is fetched too.

    The reconciler voids import-origin pendings on all of the connection's
    accounts, but only pendings on accounts whose balance IS the postings sum
    widen the fetch: checking, savings, cash and card, the set the drift check
    compares (#331, decision 74). A brokerage, loan or property account is
    valued by holdings or moved to its reported balance, so its pendings move no
    balance that the drift check compares, and some
    feeds list every fund purchase as pending forever. One such account would
    keep every sync at the maximal fetch. Its pendings are still re-checked
    whenever the window covers them. Bounded by what ONE live fetch can serve
    within the Bridge's recommended span (#490): a pending older than
    ``BRIDGE_PAGE_DAYS`` widens nothing, otherwise every sync would pay for a
    fetch past the recommendation (or an extra page) that a pending which old
    rarely needs. ``None`` when no pending is in reach."""
    floor = today - timedelta(days=simplefin.BRIDGE_PAGE_DAYS - 1)
    oldest = session.execute(
        select(func.min(Transaction.date))
        .join(Posting, Posting.transaction_id == Transaction.id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Account.connection_id == connection_id,
            Account.type.in_(drift.ELIGIBLE_TYPES),
            Transaction.status == "pending",
            Transaction.origin == "import",
            lineage.own_bank_leg_clause(),
            Transaction.date >= floor,
        )
    ).scalar_one()
    # A pending the user has already linked still awaits its own bank
    # even though the live transfer now carries its balance.
    accounts = list(
        session.scalars(
            select(Account.id).where(
                Account.connection_id == connection_id, Account.type.in_(drift.ELIGIBLE_TYPES)
            )
        )
    )
    linked = reconcile.linked_pendings(session, accounts, window_start=floor)
    if linked:
        first_receipt = session.scalar(
            select(func.min(Transaction.date)).where(Transaction.id.in_(linked))
        )
        if first_receipt is not None:
            oldest = min(oldest, first_receipt) if oldest else first_receipt
    manually_posted = reconcile.converted_pending_receipts(session, accounts, window_start=floor)
    if manually_posted:
        first_pending = min(row.date for row in manually_posted.values())
        oldest = min(oldest, first_pending) if oldest is not None else first_pending
    if oldest is None:
        return None
    return max(floor, oldest - timedelta(days=reconcile.PENDING_MATCH_WINDOW_DAYS))


def sync_connection(
    session: Session,
    *,
    connection_id: uuid.UUID,
    actor_token_id: uuid.UUID | None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch -> archive verbatim -> import, then the checks every sync runs
    (drift, feed health, the true-up, the starting balance) and one
    ``connection.sync`` audit row. Respects the daily limit.

    On failure the error status and sync.failed event are flushed but NOT
    committed — callers own the commit (and must commit to persist them).
    An exception nothing words propagates: the caller rolls back, so nothing
    of the sync is kept.
    """
    from purser.due_entries import run_job as promote_due_entries

    promote_due_entries()
    connection = get_connection(session, connection_id)
    earlier = _fetches_since(session, connection.id)
    # The provider's own sync (#688): it checks the daily limit every
    # provider shares (every sync appends raw_fetches rows no code path may
    # trim), fetches, archives and imports.
    previous_status = connection.status
    try:
        imported = providers.of_connection(connection).sync(session, connection, client=client)
    except FeedError:
        if connection.status != previous_status:
            # A scheduled transport failure also has to refresh open account
            # settings and Needs attention through the connection's topic.
            audit.record(
                session,
                actor_token_id=actor_token_id,
                action="connection.sync_failed",
                entity_type="connection",
                entity_id=connection.id,
                before={"status": previous_status},
                after={"status": connection.status},
            )
        raise
    return _finish_sync(
        session, connection, imported, actor_token_id=actor_token_id, earlier=earlier
    )


def _fetches_since(session: Session, connection_id: uuid.UUID) -> set[uuid.UUID]:
    """The connection's fetches of the last day: what a sync's own fetches
    are told apart from (the daily limit keeps it short)."""
    since = datetime.now(UTC) - timedelta(days=1)
    return set(
        session.scalars(
            select(RawFetch.id).where(
                RawFetch.connection_id == connection_id, RawFetch.fetched_at >= since
            )
        )
    )


def _account_results(
    session: Session,
    connection: Connection,
    payload: dict[str, Any],
    *,
    earlier: set[uuid.UUID],
) -> list[dict[str, Any]]:
    """Per ledger account the connection feeds (#1203): the rows this sync's
    fetches brought onto it (every page and an outage repair), and when its
    bank last reported its balance, from the account set every provider
    converts to (null when it does not say)."""
    fed = list(
        session.execute(
            select(Account.id, Account.external_id)
            .where(Account.connection_id == connection.id, Account.external_id.is_not(None))
            .order_by(Account.path)
        )
    )
    if not fed:
        return []
    ours = _fetches_since(session, connection.id) - earlier
    counts: dict[uuid.UUID, int] = (
        dict(
            session.execute(
                select(Posting.account_id, func.count(func.distinct(Transaction.id)))
                .join(Transaction, Transaction.id == Posting.transaction_id)
                .where(
                    Transaction.source_fetch_id.in_(ours),
                    Posting.account_id.in_([account_id for account_id, _ in fed]),
                    lineage.own_bank_leg_clause(),
                )
                .group_by(Posting.account_id)
            )
            .tuples()
            .all()
        )
        if ours
        else {}
    )
    reported = {
        str(sf_account.get("id")): drift.balance_day(sf_account.get("balance-date"))
        for sf_account in payload.get("accounts") or []
        if isinstance(sf_account, dict)
    }
    return [
        {
            "account_id": account_id,
            "imported": counts.get(account_id, 0),
            "balance_date": reported.get(str(external_id)),
        }
        for account_id, external_id in fed
    ]


def _finish_sync(
    session: Session,
    connection: Connection,
    imported: providers.Synced,
    *,
    actor_token_id: uuid.UUID | None,
    earlier: set[uuid.UUID],
) -> dict[str, Any]:
    """What every sync runs after its import, whatever the provider.
    ``earlier``: the connection's fetches from before this sync."""
    from purser import starting_balance
    from purser.feed import trueup

    raw, payload, stats = imported.raw, imported.payload, imported.stats
    redescribed = stats.pop("redescribed")
    sign_changes = stats.pop("sign_changes")
    if sign_changes:
        from purser.feed import sign_changes as sign_change_alerts

        sign_change_alerts.notify(session, sign_changes)
    # Post-import, pre-audit: the check compares against the just-imported
    # ledger, and the audit lookup inside it must still see the PREVIOUS
    # sync's row (its observation block is the consecutive-sync gate memory).
    drift_obs = drift.check_after_sync(
        session, connection=connection, payload=payload, raw_fetch=raw
    )
    # Before the audit row below, like the drift check: the lookup of the
    # previous syncs' feed_health blocks must not see this sync's (#480).
    feed_health = health.check_after_sync(
        session,
        connection=connection,
        payload=payload,
        raw_fetch=raw,
        today=clock.ledger_today(),
        stale_days=appsettings.effective().feed_stale_days,
        window_start=imported.window_start,
    )
    gap_repair = imported.repair(feed_health) if imported.repair is not None else None
    # Rows that arrived before an account's horizon (a gap window, an outage
    # repair, a backdated entry since the last pass), or a basis the drift
    # check has learned since: the starting balance follows (decision 123),
    # before the true-up reads a brokerage account's postings (decision 194).
    reseated = starting_balance.reseat_all(session, connection_id=connection.id)
    # After every import of this sync (gap repair included), so the postings
    # it compares are complete: a feed-holdings brokerage account's cash is
    # put in step with its broker's balance (decision 119). Never raises.
    true_ups = trueup.run_after_sync(
        session,
        connection=connection,
        payload=payload,
        raw_fetch=raw,
        stale_days=appsettings.effective().feed_stale_days,
    )
    links.observe(
        session,
        connection,
        links.listing(payload, complete=imported.complete_account_list),
        raw,
        _latest_sync_after(session, connection.id),
        outside_scope=imported.accounts_outside_scope,
    )
    connection.last_fetch_at = datetime.now(UTC)
    connection.status = "warning" if envelope.needs_attention(payload) else "active"
    issues = [issue.as_dict() for issue in envelope.issues(payload)]
    api_messages = envelope.api_messages(payload)
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="connection.sync",
        entity_type="connection",
        entity_id=connection.id,
        after={
            "raw_fetch_id": str(raw.id),
            **imported.audit,
            **stats,
            **({"redescribed": redescribed} if redescribed else {}),
            # Rows the bank re-sent with the opposite sign (#638), each with
            # its account, date, original_id and whether it was skipped.
            **({"sign_changes": sign_changes} if sign_changes else {}),
            "errors": envelope.messages(payload),
            "issues": issues,
            **({"api_messages": api_messages} if api_messages else {}),
            "protocol_version": envelope.version(payload),
            "balance_drift": drift_obs,
            health.BLOCK_KEY: feed_health,
            **({"gap_repair": gap_repair} if gap_repair else {}),
            **({"balance_true_up": true_ups} if true_ups else {}),
            **({"starting_balances": reseated} if reseated else {}),
        },
    )
    result: dict[str, Any] = {
        "raw_fetch_id": raw.id,
        **stats,
        "errors": envelope.messages(payload),
        "issues": issues,
        **imported.result,
        "accounts": _account_results(session, connection, payload, earlier=earlier),
    }
    if gap_repair:
        result["gap_repair"] = gap_repair
    adjusted = [t for t in true_ups if t["status"] == trueup.ADJUSTED]
    if adjusted:
        result["balance_true_ups"] = adjusted
    return result


def _refuse_without_refetch(connection: Connection, what: str) -> None:
    if not providers.of_connection(connection).supports_refetch:
        raise FeedError(
            f"this connection has no {what}: its holdings and balances arrive with every sync"
        )


def pages(start: date, end: date) -> list[tuple[date, date]]:
    """``start``..``end`` (inclusive) in windows of at most
    ``BRIDGE_PAGE_DAYS`` days, oldest first, each overlapping the previous by
    a day (the idempotent import eats it) (#490)."""
    out: list[tuple[date, date]] = []
    span = timedelta(days=simplefin.BRIDGE_PAGE_DAYS - 1)
    cursor = start
    while True:
        page_end = min(cursor + span, end)
        out.append((cursor, page_end))
        if page_end >= end:
            return out
        cursor = page_end  # 1-day overlap: the next page starts on this page's last day


def _refetch_window(
    session: Session,
    connection: Connection,
    *,
    access_url: str,
    start: date,
    end: date,
    external_ids: list[str],
    client: httpx.Client | None,
) -> tuple[list[RawFetch], dict[str, Any]]:
    """Fetch ``start``..``end`` (inclusive) for the given feed accounts in
    ``BRIDGE_PAGE_DAYS`` pages (#490), archive each page, and import it as a
    gap window (#481): ``window_start=None`` so no live pending is reconciled
    against a partial slice, and every posted row in it is checked for
    re-description (``tail_before`` past the page's end). The Bridge gives
    requests narrowed by ``account`` their own quota; each archived page
    still counts toward Purser's daily guard. Returns the archived pages and
    the summed import counts."""
    raws: list[RawFetch] = []
    totals: dict[str, Any] = {}
    provider = simplefin_provider.PROVIDER  # the one provider that supports_refetch
    for page_start, page_end in pages(start, end):
        payload = provider.fetch(
            access_url,
            start=page_start,
            end=page_end + timedelta(days=1),  # end-date is exclusive in the protocol
            include_pending=False,
            accounts=external_ids,
            client=client,
        )
        raw = _archive_payload(session, connection.id, payload)
        stats = importer.import_fetch(
            session, raw, window_start=None, tail_before=page_end + timedelta(days=1)
        )
        raws.append(raw)
        for key, value in stats.items():
            if isinstance(value, int):
                totals[key] = totals.get(key, 0) + value
    return raws, totals


def refetch_connection(
    session: Session,
    *,
    connection_id: uuid.UUID,
    start: date,
    end: date | None,
    accounts: list[str] | None,
    actor_token_id: uuid.UUID | None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Re-fetch a date range on demand (#481), for repairs a user or agent
    starts by hand — a gap the automatic repair could not see, such as one
    from before it existed. ``accounts`` are ledger account paths or ids
    mapped to this connection (default: all of them). Same guards as sync:
    the daily budget, a range of at most ``BRIDGE_MAX_RANGE_DAYS`` fetched in
    ``BRIDGE_PAGE_DAYS`` pages,
    archive first, idempotent import. Never touches ``last_fetch_at``, the
    status or the backfill cursor."""
    connection = get_connection(session, connection_id)
    _refuse_without_refetch(connection, "date-range refetch")
    if connection.credential_enc is None:
        raise FeedError("connection has no access URL to fetch")
    # The user's dates are ledger days: "today" is the household's (#471).
    today = clock.ledger_today()
    end = end or today
    if end < start:
        raise FeedError("end must not be before start")
    if end > today:
        raise FeedError("end must not be in the future")
    if (end - start).days + 1 > simplefin.BRIDGE_MAX_RANGE_DAYS:
        raise FeedError(
            f"a refetch covers at most {simplefin.BRIDGE_MAX_RANGE_DAYS} days; split the range"
        )
    mapped = list(
        session.execute(
            select(Account).where(
                Account.connection_id == connection.id, Account.external_id.is_not(None)
            )
        ).scalars()
    )
    if accounts:
        chosen = []
        for ref in accounts:
            match = [a for a in mapped if str(a.id) == ref or a.path == ref]
            if not match:
                raise FeedError(f"{ref} is not an account mapped to this connection")
            chosen.append(match[0])
    else:
        chosen = mapped
    if not chosen:
        raise FeedError("no accounts are mapped to this connection")
    needed = len(pages(start, end))
    if _fetches_today(session, connection.id) + needed > simplefin.BRIDGE_MAX_FETCHES_PER_DAY:
        raise FeedError(
            f"Bridge rate limit: this range needs {needed} fetch(es) and the day's "
            f"{simplefin.BRIDGE_MAX_FETCHES_PER_DAY} would be exceeded; try later"
        )
    provider = simplefin_provider.PROVIDER  # the one provider that supports_refetch
    access_url = provider.credential(connection)
    try:
        raws, stats = _refetch_window(
            session,
            connection,
            access_url=access_url,
            start=start,
            end=end,
            external_ids=sorted(str(a.external_id) for a in chosen),
            client=client,
        )
    except provider.error as exc:
        raise FeedError(f"refetch failed: {exc}") from exc
    raw = raws[-1]
    result: dict[str, Any] = {
        "raw_fetch_id": raw.id,
        "pages": len(raws),
        "start": start,
        "end": end,
        "accounts": sorted(a.path for a in chosen),
        **{
            key: stats[key]
            for key in (
                "imported",
                "skipped",
                "skipped_before_feed_start",
                "skipped_masked_duplicate",
                "skipped_redescribed",
                "sign_changed",
                "skipped_sign_changed",
                "linked_trade_cash",
            )
        },
        **(
            {"split_backing_attached": stats["split_backing_attached"]}
            if stats.get("split_backing_attached")
            else {}
        ),
    }
    from purser import starting_balance

    reseated = starting_balance.reseat_all(session, connection_id=connection.id)
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="connection.refetch",
        entity_type="connection",
        entity_id=connection.id,
        after={
            **result,
            "raw_fetch_id": str(raw.id),
            "start": start.isoformat(),
            "end": end.isoformat(),
            **({"starting_balances": reseated} if reseated else {}),
        },
    )
    return result


def _first_fetch_window_start(session: Session, connection_id: uuid.UUID) -> date | None:
    """The oldest date the first sync already covered: min(fetched_at) minus the
    first-sync window (FIRST_SYNC_DAYS). ``None`` when no fetch exists yet — the
    caller can't backfill a connection that has never synced. This is the seed
    for ``backfill_cursor`` (the archive doesn't record request params)."""
    earliest = session.execute(
        select(func.min(RawFetch.fetched_at)).where(
            RawFetch.connection_id == connection_id, RawFetch.bank_link_check.is_(False)
        )
    ).scalar_one()
    if earliest is None:
        return None
    return earliest.date() - timedelta(days=FIRST_SYNC_DAYS)


def _qif_overlap_counts(
    session: Session, connection_id: uuid.UUID, start: date, end: date
) -> dict[str, int]:
    """Manual-QIF ledger rows (``origin='import'`` AND ``source_fetch_id`` NULL)
    on this connection's mapped accounts that fall inside the backfilled date
    range. SimpleFIN rows always carry a ``source_fetch_id``, so a NULL one is a
    hand-imported QIF line — overlapping one is a duplicate-risk *warning*, never
    a skip (content-hash still dedups identical rows; near-duplicates won't)."""
    rows = session.execute(
        select(Account.path, func.count(func.distinct(Transaction.id)))
        .select_from(Account)
        .join(Posting, Posting.account_id == Account.id)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(
            Account.connection_id == connection_id,
            Transaction.origin == "import",
            Transaction.source_fetch_id.is_(None),
            Transaction.date >= start,
            Transaction.date <= end,
        )
        .group_by(Account.path)
    ).all()
    return {str(path): count for path, count in rows if count}


def backfill_connection(
    session: Session,
    *,
    connection_id: uuid.UUID,
    actor_token_id: uuid.UUID | None,
    windows: int = 4,
    target_date: date | None = None,
    accounts: list[str] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Page historical windows BACKWARD from the first sync's start (issue #126).

    Mirrors ``sync_connection``'s archive-then-import shape but walks toward the
    past: each window is a range of up to 45 days
    (``simplefin.BRIDGE_PAGE_DAYS``) ending one day into already-covered
    territory (1-day overlap; idempotent import eats it), archived verbatim as a
    RawFetch, then imported with ``window_start=None``.

    ``window_start=None`` is MANDATORY: it makes ``import_fetch`` skip
    vanished-pending reconciliation. A backfill payload is an old, pending-free
    window; reconciling live pendings against it would wrongly void every one.

    Backfill NEVER touches ``last_fetch_at`` (that drives the incremental sync
    window) or ``connection.status``, and emits no sync events. It shares the
    daily fetch budget with sync via ``_fetches_today`` and reserves
    ``BACKFILL_RESERVE_FETCHES`` for the scheduled sync + one manual sync.

    ``accounts`` focuses the run on specific external ids (issue #154) via the
    bridge's repeatable ``account`` param. Advisory — a bridge that ignores it
    returns everyone and per-account ``feed_start`` still guards the import.
    A filtered run's empty streak proves only the FILTERED accounts exhausted,
    so it stops (``empty_history``) without latching ``backfill_complete``.

    Returns a result dict; ``stopped_because`` is one of ``complete`` (already
    exhausted — no fetch), ``empty_history`` (empty-window streak), ``target_
    reached``, ``rate_budget`` (day's reserved budget ran out mid-run),
    ``windows_exhausted`` (did the requested count), or ``fetch_error`` (a
    SimpleFinError — partial result, cursor kept, status untouched).
    """
    connection = get_connection(session, connection_id)
    _refuse_without_refetch(connection, "older history to backfill in this version")

    if connection.backfill_complete:
        return {
            "windows_fetched": 0,
            "coverage_start": None,
            "coverage_end": None,
            "imported": 0,
            "skipped": 0,
            "skipped_before_feed_start": 0,
            "skipped_masked_duplicate": 0,
            "skipped_redescribed": 0,
            "sign_changed": 0,
            "skipped_sign_changed": 0,
            "linked_trade_cash": 0,
            "split_backing_attached": 0,
            "empty_windows": 0,
            "backfill_complete": True,
            "stopped_because": "complete",
            "qif_overlap": {},
        }

    if connection.credential_enc is None:
        raise FeedError("connection has no access URL to backfill")

    cursor = connection.backfill_cursor
    if cursor is None:
        cursor = _first_fetch_window_start(session, connection.id)
        if cursor is None:
            raise FeedError("no raw fetches yet — run a sync first")

    # Budget: bounded by the request, the per-run cap, and the day's remaining
    # fetches minus the reserve. Backfill's archived RawFetches count toward
    # _fetches_today automatically, so the same guard covers sync and backfill.
    requested = min(windows, BACKFILL_MAX_WINDOWS_PER_RUN)
    budget = (
        simplefin.BRIDGE_MAX_FETCHES_PER_DAY
        - BACKFILL_RESERVE_FETCHES
        - _fetches_today(session, connection.id)
    )
    if budget <= 0:
        raise FeedError(
            f"Bridge rate limit reached ({simplefin.BRIDGE_MAX_FETCHES_PER_DAY} fetches/day); "
            "try later"
        )
    n = min(requested, budget)

    provider = simplefin_provider.PROVIDER  # the one provider that supports_refetch
    access_url = provider.credential(connection)
    floor = target_date or date.min

    windows_fetched = 0
    imported = 0
    skipped = 0
    skipped_before_feed_start = 0
    skipped_masked_duplicate = 0
    skipped_redescribed = 0
    sign_changed = 0
    skipped_sign_changed = 0
    linked_trade_cash = 0
    split_backing_attached = 0
    empty_windows = 0
    empty_streak = 0
    coverage_start: date | None = None
    coverage_end: date | None = None
    # Default reason if the loop finishes without an early stop: budget-limited
    # runs report rate_budget, otherwise we simply did the requested count.
    stopped_because = "rate_budget" if n < requested else "windows_exhausted"

    for _ in range(n):
        end = cursor + timedelta(days=BACKFILL_WINDOW_OVERLAP_DAYS)
        start = max(end - timedelta(days=simplefin.BRIDGE_PAGE_DAYS), floor)
        try:
            payload = provider.fetch(
                access_url,
                start=start,
                end=end,
                include_pending=False,
                accounts=accounts,
                client=client,
            )
        except provider.error:
            # Partial result: keep the cursor where it is, do NOT raise, touch
            # status, emit an event, or move last_fetch_at.
            stopped_because = "fetch_error"
            break

        raw = _archive_payload(session, connection.id, payload)
        stats = importer.import_fetch(session, raw, window_start=None)
        imported += stats["imported"]
        skipped += stats["skipped"]
        skipped_before_feed_start += stats["skipped_before_feed_start"]
        skipped_masked_duplicate += stats["skipped_masked_duplicate"]
        skipped_redescribed += stats["skipped_redescribed"]
        sign_changed += stats["sign_changed"]
        skipped_sign_changed += stats["skipped_sign_changed"]
        linked_trade_cash += stats["linked_trade_cash"]
        split_backing_attached += stats.get("split_backing_attached", 0)

        windows_fetched += 1
        if coverage_end is None:
            coverage_end = end
        coverage_start = start
        cursor = start
        connection.backfill_cursor = start
        session.flush()  # persist progress per window; the API layer commits

        payload_txns = sum(
            len(sf_account.get("transactions", []) or [])
            for sf_account in provider.account_set(payload).get("accounts", [])
        )
        if payload_txns == 0:
            empty_windows += 1
            empty_streak += 1
        else:
            empty_streak = 0

        if empty_streak >= BACKFILL_EMPTY_STREAK_STOP:
            # A filtered run's emptiness proves only the filtered accounts'
            # history exhausted — latching would wrongly mark the WHOLE
            # connection complete (#154). Unfiltered runs latch as before.
            if not accounts:
                connection.backfill_complete = True
                session.flush()
            stopped_because = "empty_history"
            break
        if target_date is not None and start <= target_date:
            stopped_because = "target_reached"
            break

    qif_overlap: dict[str, int] = {}
    if coverage_start is not None and coverage_end is not None:
        qif_overlap = _qif_overlap_counts(session, connection.id, coverage_start, coverage_end)

    result: dict[str, Any] = {
        "windows_fetched": windows_fetched,
        "coverage_start": coverage_start,
        "coverage_end": coverage_end,
        "imported": imported,
        "skipped": skipped,
        "skipped_before_feed_start": skipped_before_feed_start,
        "skipped_masked_duplicate": skipped_masked_duplicate,
        "skipped_redescribed": skipped_redescribed,
        "sign_changed": sign_changed,
        "skipped_sign_changed": skipped_sign_changed,
        "linked_trade_cash": linked_trade_cash,
        "split_backing_attached": split_backing_attached,
        "empty_windows": empty_windows,
        "backfill_complete": connection.backfill_complete,
        "stopped_because": stopped_because,
        "qif_overlap": qif_overlap,
    }
    # A backfill is older history by definition: every account's starting
    # balance gives way by the rows it brought in (decision 123).
    from purser import starting_balance

    reseated = starting_balance.reseat_all(session, connection_id=connection.id)
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="connection.backfill",
        entity_type="connection",
        entity_id=connection.id,
        after={
            **result,
            "coverage_start": coverage_start.isoformat() if coverage_start else None,
            "coverage_end": coverage_end.isoformat() if coverage_end else None,
            **({"starting_balances": reseated} if reseated else {}),
        },
    )
    return result


@dataclass
class SyncOutcome:
    """One connection's part of ``sync_connections``: its sync's result, or
    the error that stopped it."""

    connection_id: uuid.UUID
    provider: str | None
    result: dict[str, Any] | None = None
    error: Exception | None = None

    @property
    def message(self) -> str | None:
        """The error in the provider's own words; a crash nothing words says
        only that (its details are in the server log, never an answer)."""
        if self.error is None:
            return None
        if isinstance(self.error, FeedError | crypto.EncryptionKeyMissing):
            return str(self.error)
        return "the sync failed unexpectedly; the server log has the details"


def sync_connections(
    session: Session, connection_ids: list[uuid.UUID], *, actor_token_id: uuid.UUID | None
) -> list[SyncOutcome]:
    """Sync these connections one after another (decision 237): the one
    routine behind every sync, however it was started (the scheduler,
    ``POST /connections/{id}/sync``, ``POST /connections/sync``, MCP
    ``trigger_sync``). Each sync is committed on its own; a failure of one
    never stops the rest. A refusal keeps its error status and
    ``sync.failed`` event (committed); a crash is rolled back and logged. A
    copy started inert lets its refusal through (decision 200). What follows
    a sync is ``after_sync``, which a caller with an answer to give runs
    after its answer."""
    outcomes = []
    for connection_id in connection_ids:
        provider = session.scalar(select(Connection.provider).where(Connection.id == connection_id))
        outcome = SyncOutcome(connection_id=connection_id, provider=provider)
        try:
            outcome.result = sync_connection(
                session, connection_id=connection_id, actor_token_id=actor_token_id
            )
            session.commit()
        except (FeedError, crypto.EncryptionKeyMissing) as exc:
            session.commit()  # keep status="error" + the sync.failed event
            outcome.error = exc
            log.warning("sync failed", connection_id=str(connection_id))
        except inert.InertError:
            session.rollback()
            raise
        except Exception as exc:
            session.rollback()
            outcome.error = exc
            log.exception("sync crashed", connection_id=str(connection_id))
        outcomes.append(outcome)
    return outcomes


def after_sync(matching_window: ExitStack | None = None) -> None:
    """What follows every sync without a further request (decision 237), in
    this order: the matching pass (``matching.run_matching_job``, #1079,
    decision 189: a row a schedule or a hand entry settles takes its
    category before categorization asks about it), the categorization pass
    (DESIGN §11: rules, payee memory, then the configured model for misses,
    posted rows included, as the system actor), then in the same session the
    transfer cards again (decision 401), then the net-worth watermark
    (backdated feed rows dirty ``net_worth_daily``). Card payments sized from
    what is owed so far follow the new rows before the watermark (#1675). Each
    in its own session.
    Matching can take a minute on a large ledger and the model longer, so a
    caller with an answer to give runs this after the answer. Never raises:
    a failing pass never stops the next. Last, the new rows' clearing is
    settled (``clearing_open``, #1432)."""
    from purser import categorize, clearing_open, networth, schedules, transfers
    from purser.db import get_sessionmaker
    from purser.matching import run_matching_job

    with matching_window or nullcontext():
        run_matching_job()  # never raises: it rolls back and logs
    with get_sessionmaker()() as session:
        try:
            stats = categorize.run(session, token=None)
            session.commit()
            if any(stats.values()):
                log.info("post-sync categorization", **stats)
        except Exception:
            session.rollback()
            log.exception("post-sync categorization failed")
        try:
            # The cards again, now that rules have filed the new rows: a pair
            # both of whose rows are filed is no card (decision 401).
            transfers.sync_candidate_suggestions(session)
            session.commit()
        except Exception:
            session.rollback()
            log.exception("post-sync transfer card sync failed")
        try:
            # Card payments that follow what the card owes so far (#1675).
            schedules.refresh_owed_so_far(session)
            session.commit()
        except Exception:
            session.rollback()
            log.exception("post-sync card payment refresh failed")
    networth.consume_watermark()
    clearing_open.settle()


def start_after_sync(window: ExitStack) -> None:
    """Hand matching off to a background thread after an MCP import commits."""
    from threading import Thread

    try:
        Thread(target=after_sync, args=(window,), name="purser-after-sync", daemon=True).start()
    except BaseException:
        window.close()
        raise


def live_connection_ids(session: Session) -> list[uuid.UUID]:
    """Every connection that still syncs (not removed), oldest first."""
    return list(
        session.scalars(
            select(Connection.id)
            .where(Connection.status != "disabled")
            .order_by(Connection.created_at, Connection.id)
        )
    )


def sync_all_active() -> None:
    """Scheduled sync for every active connection (worker/serve job): the
    same routine as a sync started by hand, then ``after_sync`` inline
    (there is no request to background off of)."""
    from purser.db import get_sessionmaker
    from purser.feed.sync_window import through_matching

    with ExitStack() as window:
        with get_sessionmaker()() as session:
            window.enter_context(through_matching())
            sync_connections(session, live_connection_ids(session), actor_token_id=None)
        after_sync(window.pop_all())


def sync_owed_since(slot: datetime, session: Session | None = None) -> bool:
    """True when a connection the scheduled sync covers has seen no sync
    attempt since ``slot``: no fetch (``last_fetch_at``) and no recorded
    failure (its ``sync.failed`` events), and it existed before then. What
    the scheduler asks at startup about a slot that passed while Purser was
    not running (#584). ``session`` is for a caller that already holds one."""
    from purser.db import get_sessionmaker
    from purser.models import Event

    failed_at = (
        select(func.max(Event.at))
        .where(Event.type == "sync.failed", Event.entity_id == Connection.id)
        .correlate(Connection)
        .scalar_subquery()
    )
    query = select(Connection.last_fetch_at, Connection.created_at, failed_at).where(
        Connection.status != "disabled"
    )
    if session is not None:
        rows = session.execute(query).all()
    else:
        with get_sessionmaker()() as own:
            rows = own.execute(query).all()
    for last_fetch_at, created_at, last_failure in rows:
        seen = [t for t in (last_fetch_at, created_at, last_failure) if t is not None]
        if seen and max(seen) < slot:
            return True
    return False


def _latest_sync_after(session: Session, connection_id: uuid.UUID) -> dict[str, Any]:
    row = session.execute(
        select(AuditLog)
        .where(
            AuditLog.action == "connection.sync",
            AuditLog.entity_type == "connection",
            AuditLog.entity_id == connection_id,
        )
        .order_by(*audit.latest_first())
        .limit(1)
    ).scalar_one_or_none()
    return dict((row.before_after or {}).get("after") or {}) if row else {}


def latest_sync_gap_fetches(session: Session, connection_id: uuid.UUID) -> list[RawFetch]:
    """The older pages the latest completed sync fetched before its final one
    (#490: a first sync and a long-idle catch-up are paged), oldest first;
    empty when that sync was one page or its audit row is gone."""
    ids = _latest_sync_after(session, connection_id).get("gap_raw_fetch_ids") or []
    found = [session.get(RawFetch, uuid.UUID(str(raw_id))) for raw_id in ids]
    return [raw for raw in found if raw is not None]


def latest_sync_fetch(session: Session, connection_id: uuid.UUID) -> RawFetch | None:
    """The fetch of the connection's most recent completed sync — the one that
    lists every account and every bank's errors. The newest archived fetch is
    not always it: an outage repair (#481), a manual refetch or a focused
    backfill archives a payload narrowed to a few accounts, which would make
    discovery, health and the map re-import see only those. Falls back to the
    newest fetch when no sync audit row names one (a pruned trail)."""
    raw_id = _latest_sync_after(session, connection_id).get("raw_fetch_id")
    if raw_id:
        found = session.get(RawFetch, uuid.UUID(str(raw_id)))
        if found is not None:
            return found
    return session.execute(
        select(RawFetch)
        .where(RawFetch.connection_id == connection_id, RawFetch.bank_link_check.is_(False))
        .order_by(RawFetch.fetched_at.desc())
        .limit(1)
    ).scalar_one_or_none()


# Account types whose bank-reported available balance means something
# (#483): spendable cash, or the credit left on a card. A brokerage or loan
# often reports 0.00 there, which means nothing.
AVAILABLE_BALANCE_TYPES = ("checking", "savings", "cash", "credit_card")


def _available(sf_account: dict[str, Any], mapped: Account | None) -> str | None:
    """The bank's available balance when it says something: present,
    different from the balance, and on a cash or card account (unmapped
    accounts show it whenever it differs, since their type is unknown)."""
    available = sf_account.get("available-balance")
    if available is None or str(available) == str(sf_account.get("balance")):
        return None
    if mapped is not None and mapped.type not in AVAILABLE_BALANCE_TYPES:
        return None
    return str(available)


def discover_accounts(session: Session, connection_id: uuid.UUID) -> list[dict[str, Any]]:
    """SimpleFIN accounts from the latest archived payload, with their current
    Purser mapping and — for mapped cash/card accounts, and a hand-tracked
    brokerage account whose feed balance is its cash (decision 103) — the live
    reported-vs-ledger drift (the wizard and Settings → Connections consume this).

    The drift here is ungated and recomputed on every read: the UI shows the
    current raw comparison immediately, while the event stream stays behind
    the emission gate (deliberate asymmetry, DESIGN §7.3). It is measured on
    the basis each account's sync history selects (decision 64), or on the
    account's pin (decision 83), reported as ``drift_basis`` with
    ``drift_basis_pinned`` and the history's own pick in
    ``drift_basis_learned``."""
    connection = get_connection(session, connection_id)
    latest = latest_sync_fetch(session, connection.id)
    if latest is None:
        raise FeedError("no fetches yet; sync the connection first")

    blocks = drift.recent_blocks(session, connection.id)  # basis history, read once
    payload = envelope.load(latest)
    ambiguous = envelope.duplicate_account_ids(payload)
    ignored = ignored_external_ids(session, connection.id)
    # What the map form starts from (decision 126): one proposal per account
    # still waiting, unique across the whole plan.
    from purser.feed import proposals

    proposed = {
        p.external_id: p
        for p in proposals.plan(session)
        if p.connection_id == connection.id and p.action != "blocked"
    }
    discovered = []
    for sf_account in payload.get("accounts", []):
        institution = envelope.institution_of(payload, sf_account)
        mapped = session.execute(
            select(Account).where(
                Account.connection_id == connection.id,
                Account.external_id == sf_account["id"],
            )
        ).scalar_one_or_none()
        comp = (
            drift.live_compare(session, account=mapped, sf_account=sf_account, blocks=blocks)
            if mapped is not None and sf_account["id"] not in ambiguous
            else None
        )
        discovered.append(
            {
                "external_id": sf_account["id"],
                "name": sf_account.get("name"),
                "org": institution.name if institution else None,
                "conn_id": institution.conn_id if institution else None,
                "ambiguous": sf_account["id"] in ambiguous,
                "ignored": mapped is None and sf_account["id"] in ignored,
                "proposal": _proposal_fields(proposed.get(str(sf_account["id"]))),
                "currency": sf_account.get("currency", "USD"),
                "balance": sf_account.get("balance"),
                "available_balance": _available(sf_account, mapped),
                "balance_date": drift.balance_day(sf_account.get("balance-date")),
                "mapped_account_id": mapped.id if mapped else None,
                "mapped_account_path": mapped.path if mapped else None,
                "mapped_account_name": mapped.name if mapped else None,
                "ledger_balance": drift.canonical(comp.pending) if comp else None,
                "drift": drift.canonical(comp.delta) if comp and comp.delta != 0 else None,
                "drift_basis": comp.basis if comp else None,
                "drift_basis_pinned": comp.pinned if comp else False,
                "drift_basis_learned": comp.learned_basis if comp else None,
                # A provider that states the account number's last characters
                # apart from the name (Plaid, #961); the route keeps it for an
                # administrator's own sign-in. A SimpleFIN account has
                # none, and its row is unchanged.
                **({"mask": sf_account[envelope.MASK]} if sf_account.get(envelope.MASK) else {}),
            }
        )
    return discovered


def _proposal_fields(proposal: Any) -> dict[str, Any] | None:
    if proposal is None:
        return None
    return {
        "action": proposal.action,
        "name": proposal.name,
        "type": proposal.type,
        "type_basis": proposal.type_basis,
        "confident": proposal.confident,
        "path": proposal.path,
        "starting_balance": proposal.starting_balance,
        "duplicate_of": proposal.duplicate_of,
        "note": proposal.as_dict().get("note"),
        "investment_kind": proposal.investment_kind,
    }


def ignored_external_ids(session: Session, connection_id: uuid.UUID) -> set[str]:
    """The connection's feed accounts an admin chose not to track (#560)."""
    return set(
        session.execute(
            select(IgnoredFeedAccount.external_id).where(
                IgnoredFeedAccount.connection_id == connection_id
            )
        ).scalars()
    )


def set_ignored(
    session: Session,
    *,
    connection_id: uuid.UUID,
    external_id: str,
    ignored: bool,
    actor_token_id: uuid.UUID | None,
) -> bool:
    """Ignore a delivered, unmapped feed account, or track it again (#560,
    decision 112). Ignoring changes what is reported, nothing else: the
    account was not imported before and is not after, and the archive keeps
    its rows, so mapping it later imports them as for any unmapped account.
    Returns whether it is ignored now; a repeat is a no-op without an audit
    row."""
    connection = get_connection(session, connection_id)
    latest = latest_sync_fetch(session, connection.id)
    payload = envelope.load(latest) if latest else {}
    delivered = next(
        (
            a
            for a in payload.get("accounts") or []
            if isinstance(a, dict) and a.get("id") == external_id
        ),
        None,
    )
    row = session.get(IgnoredFeedAccount, (connection.id, external_id))
    if not ignored:
        if row is not None:
            session.delete(row)
            audit.record(
                session,
                actor_token_id=actor_token_id,
                action="feed_account.unignore",
                entity_type="connection",
                entity_id=connection.id,
                before={"external_id": external_id, "ignored": True},
                after={"external_id": external_id, "ignored": False},
            )
        return False
    if delivered is None:
        raise FeedError("the latest sync delivers no account with that id")
    mapped = session.execute(
        select(Account.path).where(
            Account.connection_id == connection.id, Account.external_id == external_id
        )
    ).scalar_one_or_none()
    if mapped is not None:
        raise FeedError(f"that bank account feeds {mapped}; only an unmapped account is ignored")
    if row is None:
        session.add(IgnoredFeedAccount(connection_id=connection.id, external_id=external_id))
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="feed_account.ignore",
            entity_type="connection",
            entity_id=connection.id,
            after={
                "external_id": external_id,
                "name": delivered.get("name"),
                "ignored": True,
            },
        )
    return True


def proposed_feed_starts(session: Session, accounts: list[Account]) -> dict[uuid.UUID, date]:
    """The feed start to propose when a bank account is mapped onto one of
    ``accounts`` (decision 207): the day after its newest posted row, so a new
    connection that names the bank account differently cannot bring that
    history in twice. Every origin counts: a transfer the auto-linker merged
    is a system row, and a starting balance is dated before every row. A
    pending is not a boundary: its posted copy must still come in and replace
    it. An account whose own feed start is already later keeps it, and an
    account with no posted row gets none. One query for any number of
    accounts."""
    if not accounts:
        return {}
    rows = session.execute(
        select(Posting.account_id, func.max(Transaction.date))
        .join(Transaction, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id.in_([a.id for a in accounts]),
            Transaction.status == "posted",
        )
        .group_by(Posting.account_id)
    ).all()
    own = {a.id: a.feed_start for a in accounts}
    out: dict[uuid.UUID, date] = {}
    for account_id, newest in rows:
        proposed = newest + timedelta(days=1)
        current = own[account_id]
        if current is None or proposed > current:
            out[account_id] = proposed
    return out


def proposed_feed_start(session: Session, account: Account) -> date | None:
    """``proposed_feed_starts`` for one account."""
    return proposed_feed_starts(session, [account]).get(account.id)


def remove_connection(
    session: Session,
    connection: Connection,
    *,
    actor_token_id: uuid.UUID | None,
    reason: str,
    facts: dict[str, Any],
) -> list[str]:
    """Stop a connection for good, keeping everything it brought (#1124,
    decision 207; Plaid's removal shares it, decision 179): each of its
    accounts ends its feed holdings period and is unmapped (``account.unmap``
    with ``reason``), keeping every row and starting balance; the stored
    credential is cleared and the connection kept as ``disabled``, since
    ``raw_fetches`` point at it and every reader skips it. One
    ``connection.remove`` audit row carries ``facts`` and the unmapped
    accounts. Returns their paths."""
    from purser.holdings import service as holdings_service

    unmapped = []
    for account in session.execute(
        select(Account).where(Account.connection_id == connection.id).order_by(Account.id)
    ).scalars():
        holdings_service.end_period_unmapped(session, account, actor_token_id=actor_token_id)
        before = {"external_id": account.external_id, "connection_id": str(connection.id)}
        marked = clearing.leave_feed(session, account, clock.ledger_today())
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="account.unmap",
            entity_type="account",
            entity_id=account.id,
            before=before,
            after={
                "external_id": None,
                "connection_id": None,
                "reason": reason,
                "marked_cleared": [str(stable_id) for stable_id in marked],
            },
        )
        unmapped.append(account.path)
    connection.credential_enc = None
    connection.status = "disabled"
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="connection.remove",
        entity_type="connection",
        entity_id=connection.id,
        after={**facts, "unmapped_accounts": unmapped},
    )
    return unmapped


def remove_simplefin_connection(
    session: Session,
    *,
    connection_id: uuid.UUID,
    confirm: bool,
    actor_token_id: uuid.UUID | None,
) -> dict[str, Any]:
    """Remove a SimpleFIN connection (#1124, decision 207). SimpleFIN has no
    call that revokes an access, so nothing goes out: the person revokes it
    at SimpleFIN Bridge if they want to. A Plaid link is removed on its own
    route, which tells Plaid first."""
    if not confirm:
        raise FeedError(
            "confirm first: removing stops this connection for good; its accounts keep their "
            "history and become manual until you map them again"
        )
    connection = get_connection(session, connection_id)
    if connection.status == "disabled":
        raise FeedConflict("that connection is already removed")
    if connection.provider != simplefin_provider.NAME:
        raise FeedConflict("remove a Plaid link on the Plaid page, which tells Plaid first")
    unmapped = remove_connection(
        session,
        connection,
        actor_token_id=actor_token_id,
        reason="connection_removed",
        facts={"provider": connection.provider},
    )
    return {"connection_id": connection.id, "unmapped_accounts": unmapped}


def verify_account_list(
    session: Session,
    connection: Connection,
    *,
    client: httpx.Client | None = None,
) -> tuple[links.AccountList, RawFetch]:
    """Fetch directly from the provider. Discovery and historical archives
    can help choose an account, but cannot commit a mapping."""
    if connection.credential_enc is None or (
        _fetches_today(session, connection.id) >= simplefin.BRIDGE_MAX_FETCHES_PER_DAY
    ):
        raise UnableToVerify()
    provider = providers.of_connection(connection)
    try:
        payload, complete = provider.verify_payload(connection, client=client)
    except (simplefin.SimpleFinError, plaid.PlaidError, crypto.EncryptionKeyMissing) as exc:
        raise UnableToVerify() from exc
    if not isinstance(payload, dict):
        raise UnableToVerify()
    raw = _archive_payload(session, connection.id, payload, bank_link_check=True)
    return links.listing(provider.account_set(payload), complete=complete), raw


def disconnect_account(
    session: Session, account_id: uuid.UUID, *, actor_token_id: uuid.UUID | None
) -> None:
    from purser.holdings import projection
    from purser.holdings import service as holdings_service

    account = ledger_service.get_account(session, account_id)
    projection.lock_accounts(session, [account.id])
    if account.is_virtual or account.closed_at is not None:
        raise FeedConflict("Only open ledger accounts can disconnect a bank feed")
    if account.connection_id is None:
        return
    before = {"external_id": account.external_id, "connection_id": str(account.connection_id)}
    holdings_service.end_period_unmapped(session, account, actor_token_id=actor_token_id)
    marked = clearing.leave_feed(session, account, clock.ledger_today())
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="account.unmap",
        entity_type="account",
        entity_id=account.id,
        before=before,
        after={
            "external_id": None,
            "connection_id": None,
            "reason": "account_disconnected",
            "marked_cleared": [str(stable_id) for stable_id in marked],
        },
    )


def map_account(
    session: Session,
    *,
    connection_id: uuid.UUID,
    external_id: str,
    account_id: uuid.UUID | None = None,
    create: dict[str, str] | None = None,
    starting_balance: bool = False,
    feed_start: date | None = None,
    use_available_history: bool = False,
    verified_lists: dict[uuid.UUID, tuple[links.AccountList, RawFetch]] | None = None,
    actor_token_id: uuid.UUID | None,
    client: httpx.Client | None = None,
) -> Account:
    """Map a feed account onto a Purser account (existing or new), then re-import
    the archived fetch(es) for it — the archive makes this free.

    ``starting_balance`` (decision 123): start the account from the bank's
    reported balance once its rows are in. The mapping form asks for it by
    default; the API does only what it is asked. It is skipped, never an
    error, where it does not apply: an account type whose balance is not its
    postings, or a bank that reported no usable balance.

    ``feed_start`` (decision 207): set the account's feed start (decision 40)
    before the re-import, so rows dated before it never come in. The mapping
    form and the agent's plan propose ``proposed_feed_start`` for an existing
    account; the API does only what it is asked."""
    connection = get_connection(session, connection_id)
    if connection.status == "disabled":
        # A removed connection never syncs again (decision 207): an account
        # mapped to it would stop updating with nothing ever saying so.
        raise FeedConflict("that connection is removed; map the account to a connection that syncs")
    if (account_id is None) == (create is None):
        raise FeedError("provide exactly one of account_id or create")

    if feed_start is not None and use_available_history:
        raise FeedError("Choose available history or a specific start date")
    gap_fetches = latest_sync_gap_fetches(session, connection.id)
    latest = latest_sync_fetch(session, connection.id)
    cache = {} if verified_lists is None else verified_lists
    if connection.id not in cache:
        cache[connection.id] = verify_account_list(session, connection, client=client)
    verified, raw = cache[connection.id]
    row = verified.verify(external_id)
    if row is None:
        raise UnableToVerify()
    verification = links.fact(verified, row, raw.fetched_at, raw.id)

    if account_id is not None:
        account = ledger_service.get_account(session, account_id)
    else:
        assert create is not None
        account = ledger_service.create_account(
            session,
            name=create["name"],
            type_=create.get("type", "checking"),
            path=create.get("path"),
            currency=create.get("currency", "USD"),
            investment_kind=create.get("investment_kind"),
            actor_token_id=actor_token_id,
        )
    if account.is_virtual:
        raise FeedError("cannot map a feed onto a category")
    if account.closed_at is not None:
        raise FeedError(closed_account(account.path))
    # Account before watermark (decision 88): the connection's accounts and
    # this one are locked in id order before the re-import below marks it.
    from purser.holdings import projection

    projection.lock_accounts(
        session,
        [
            *session.execute(
                select(Account.id).where(Account.connection_id == connection.id)
            ).scalars(),
            account.id,
        ],
    )
    if row.get("currency", "USD") != account.currency:
        raise MappingConflict("The bank account uses a different currency")
    holder = session.scalar(
        select(Account.id).where(
            Account.connection_id == connection.id,
            Account.external_id == external_id,
            Account.id != account.id,
        )
    )
    if holder is not None:
        raise MappingConflict("This bank account already feeds another Purser account")

    # The feed this account took until now, on the row that replaces it
    # (guardrail 5; #648 M1): a replaced mapping is otherwise lost.
    before = {
        "external_id": account.external_id,
        "connection_id": str(account.connection_id) if account.connection_id else None,
    }
    account.external_id = external_id
    account.connection_id = connection.id
    account.bank_link_evidence = verification
    # A mapped account is tracked: an earlier "ignore" no longer applies.
    session.execute(
        delete(IgnoredFeedAccount).where(
            IgnoredFeedAccount.connection_id == connection.id,
            IgnoredFeedAccount.external_id == external_id,
        )
    )
    try:
        session.flush()
    except IntegrityError as exc:
        diag = getattr(exc.orig, "diag", None)
        if getattr(diag, "constraint_name", None) != "accounts_connection_external_uniq":
            raise
        raise MappingConflict("This bank account already feeds another Purser account") from exc
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="account.map",
        entity_type="account",
        entity_id=account.id,
        before=before,
        after={"external_id": external_id, "connection_id": str(connection.id)},
    )
    if (use_available_history or feed_start is not None) and feed_start != account.feed_start:
        ledger_service.update_account(
            session,
            account_id=account.id,
            feed_start=feed_start,
            feed_start_set=True,
            actor_token_id=actor_token_id,
        )

    # The latest sync's every page (#490), oldest first: its older pages are
    # gap windows (no pending reconciliation), its final page as before.
    for gap_raw in gap_fetches:
        importer.import_fetch(session, gap_raw, window_start=None)
    if latest is not None:
        importer.import_fetch(session, latest)
    # Mapping a card/loan brings its history in (and lets the auto-linker
    # merge the payments to it): suggest the payment schedule, never activate
    # it (#234).
    from purser import schedules as schedules_service

    schedules_service.detect_for_new_liability(session, account, actor_token_id=actor_token_id)
    from purser import starting_balance as starting_balance_service

    if starting_balance and account.type in drift.ELIGIBLE_TYPES:
        try:
            with session.begin_nested():
                starting_balance_service.set_from_bank(
                    session, account_id=account.id, actor_token_id=actor_token_id
                )
        except starting_balance_service.StartingBalanceError as exc:
            log.info("no starting balance at mapping", account_id=str(account.id), why=exc.code)
    # The re-import may have put rows before another account's horizon (a
    # transfer's other leg): those starting balances follow. Never raises.
    starting_balance_service.reseat_all(session, connection_id=connection.id)
    return account


def connection_health(session: Session) -> list[dict[str, Any]]:
    rows = session.execute(select(Connection).order_by(Connection.created_at)).scalars()
    out = []
    for c in rows:
        latest = latest_sync_fetch(session, c.id)
        payload = envelope.load(latest) if latest else {}
        out.append(
            {
                "id": c.id,
                "provider": c.provider,
                "status": c.status,
                "created_at": c.created_at,
                "last_fetch_at": c.last_fetch_at,
                "last_errors": envelope.messages(payload),
                "last_issues": [issue.as_dict() for issue in envelope.issues(payload)],
                "protocol_version": envelope.version(payload) if latest else None,
                "fetches_today": _fetches_today(session, c.id),
                "next_fetch_at": next_fetch_at(session, c.id),
                "backfill_cursor": c.backfill_cursor,
                "backfill_complete": c.backfill_complete,
            }
        )
    return out
