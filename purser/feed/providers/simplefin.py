"""SimpleFIN behind the provider seam (issue #688, DESIGN §7.1).

What is SimpleFIN's own: the credential (the access URL a setup token is
claimed for, encrypted in ``connections.credential_enc``), the fetch (``GET
/accounts`` through the protocol client in ``purser.feed.simplefin``), the
archived payload's shape (the AccountSet itself, v1 or v2, so its account set
is the payload unchanged) and each row's identity: SimpleFIN's row ids are
unstable and never trusted, so a row is identified by its content.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import select

from purser import crypto, events
from purser.core import ledger as core
from purser.feed import envelope, simplefin
from purser.feed.providers import Synced
from purser.models import Account, Connection

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

NAME = "simplefin"
ACCESS_REFUSED = (
    "SimpleFIN Bridge refused Purser's access: renew Purser's access at SimpleFIN Bridge"
)


def content_identity(*, external_id: str, on: date, amount: Decimal, description: str) -> str:
    """The stored identity of one row with this content at occurrence 1: what
    ``row_identities`` gives a row with no identical row before it. The feed
    purge recomputes it from a ledger row's own facts (#786), with the raw
    amount or its negation (the mirror, decision 165)."""
    return crypto.keyed_hash(
        core.content_hash(
            external_account_id=external_id, date=on, amount=amount, description=description
        )
    )


def row_identities(sf_account: dict[str, Any], *, mirror: bool = False) -> list[str]:
    """The stored identity of every transaction in one account's payload, in
    payload order (DESIGN §7.1, decision 68).

    The hash is over the content the bank sent — the raw amount, before any
    ``feed_invert`` (decision 43) — and the n-th row identical to an earlier
    one in this payload is occurrence n, so two same-day charges at one
    merchant for one amount are two rows, not one (#275). Occurrence 1 is
    the identity every row had before the ordinal existed, so history already
    in the ledger keeps its hash; the count restarts in every payload, so a
    re-fetched overlap lands on hashes that already exist.

    ``mirror`` gives each row the identity the same bank line would have with
    the opposite raw amount, occurrence ordinal included (#638, decision
    165). Negating every amount maps identical rows onto identical rows, so
    the ordinals are the same as the plain list's.
    """
    external_id = str(sf_account["id"])
    sign = Decimal(-1) if mirror else Decimal(1)

    def identity(sf_tx: dict[str, Any], occurrence: int = 1) -> str:
        return core.content_hash(
            external_account_id=external_id,
            date=envelope.row_time(sf_tx).date(),
            amount=sign * Decimal(str(sf_tx["amount"])),
            description=str(sf_tx.get("description") or ""),
            occurrence=occurrence,
        )

    transactions = sf_account.get("transactions", [])
    # "Identical" means the same occurrence-1 hash, so the ordinal can never
    # disagree with content_hash about which rows are the same content.
    firsts = [identity(sf_tx) for sf_tx in transactions]
    return [
        # keyed_hash composes the sha256 identity into the hardened form
        # stored in transactions.content_hash (#137); the recipe is unchanged.
        crypto.keyed_hash(first if occurrence == 1 else identity(sf_tx, occurrence))
        for sf_tx, first, occurrence in zip(
            transactions, firsts, core.occurrence_ordinals(firsts), strict=True
        )
    ]


def mirror_identities(sf_account: dict[str, Any]) -> list[str | None]:
    """Each row's mirror identity for the sign-change guard (#638, decision
    165): the content recipe with the raw amount negated. A content identity
    always has a mirror, so no entry is None for SimpleFIN; a provider that
    identifies a row by a stable id has no mirror for it and answers None,
    which the guard passes over (#688)."""
    return list(row_identities(sf_account, mirror=True))


def _sync(session: "Session", *, connection: Connection, client: httpx.Client | None) -> Synced:
    """A SimpleFIN sync's fetch and import. Respects Bridge limits.

    The window starts at the resync overlap behind ``last_fetch_at``, or
    further back while an older pending on a cash or card account is still
    open, so every such pending is re-checked against the bank on every sync
    (#282). Rows dated before the overlap start were fetched only for that
    reach: every import this sync makes passes it as ``tail_before``, and the
    importer skips a re-described copy of a row the ledger holds there (#331).
    """
    from purser.feed import importer, service

    if service._fetches_today(session, connection.id) >= simplefin.BRIDGE_MAX_FETCHES_PER_DAY:
        raise service.FeedError("Bridge rate limit reached (24 fetches/day); try later")
    # The fetch window lives in the Bridge's frame, not the ledger day
    # (decision 105): imported rows are dated by their epoch's UTC date and the
    # Bridge counts its 90-day reach back from now, so the window, its gap
    # splitting and the pending floor use the UTC date. Staleness below is a
    # ledger-day judgment and takes clock.ledger_today().
    today = datetime.now(UTC).date()
    if connection.last_fetch_at is not None:
        start = (connection.last_fetch_at - timedelta(days=service.RESYNC_OVERLAP_DAYS)).date()
    else:
        start = today - timedelta(days=service.FIRST_SYNC_DAYS)
    overlap_start = start  # where this sync would start with no pending to re-check
    pending_start = service._open_pendings_start(session, connection.id, today)
    if pending_start is not None and pending_start < start:
        start = pending_start

    if connection.credential_enc is None:
        raise service.FeedError(
            "that connection is removed; it no longer syncs"
            if connection.status == "disabled"
            else "connection has no access URL to sync"
        )
    provider = PROVIDER
    access_url = provider.credential(connection)

    def _fetch(window_start: date, window_end: date | None) -> dict[str, Any]:
        try:
            return provider.fetch(access_url, start=window_start, end=window_end, client=client)
        except simplefin.SimpleFinError as exc:
            connection.status = "error"
            events.emit(
                session,
                type_="sync.failed",
                entity_type="connection",
                entity_id=connection.id,
                payload={
                    "error": str(exc),
                    # The Bridge refused Purser's own access (revoked, or the
                    # subscription lapsed): what Needs attention says (#1098).
                    **({"access_refused": ACCESS_REFUSED} if exc.status in (401, 402, 403) else {}),
                },
            )
            session.flush()
            raise service.FeedError(f"sync failed: {exc}") from exc

    # A range longer than the Bridge's recommended span (a first sync, a
    # long-idle connection) is paged (#218, #490): the older portion as capped
    # gap windows imported with window_start=None — a partial slice must never
    # reconcile live pendings — then the final ≤45-day window normally so
    # pending transitions land as usual.
    # The final window has no end-date, so it runs to "now": keep it to at
    # most BRIDGE_PAGE_DAYS - 1 whole days so it stays inside the span.
    span = timedelta(days=simplefin.BRIDGE_PAGE_DAYS)
    gap_windows: list[tuple[date, date]] = []
    while (today - start).days > simplefin.BRIDGE_PAGE_DAYS - 1:
        window_end = start + span
        gap_windows.append((start, window_end))
        start = window_end - timedelta(days=service.BACKFILL_WINDOW_OVERLAP_DAYS)
    if len(gap_windows) > service.SYNC_GAP_WINDOWS_MAX:
        uncovered = gap_windows[: -service.SYNC_GAP_WINDOWS_MAX]
        gap_windows = gap_windows[-service.SYNC_GAP_WINDOWS_MAX :]
        service.log.warning(
            "sync.gap_truncated",
            connection_id=str(connection.id),
            uncovered_start=uncovered[0][0].isoformat(),
            uncovered_end=uncovered[-1][1].isoformat(),
        )
    gap_stats: dict[str, int] = {}
    gap_raw_ids: list[str] = []
    # Rows the sign-change guard saw on every page (#638): the person hears
    # of them once per sync, summed per account, after the last page.
    sign_changes: list[dict[str, str]] = []
    for gap_start, gap_end in gap_windows:
        if service._fetches_today(session, connection.id) >= simplefin.BRIDGE_MAX_FETCHES_PER_DAY:
            raise service.FeedError("Bridge rate limit reached (24 fetches/day); try later")
        gap_payload = _fetch(gap_start, gap_end)
        gap_raw = service._archive_payload(session, connection.id, gap_payload)
        gap_raw_ids.append(str(gap_raw.id))
        # A gap window is overlap territory, never widened: tail_before keeps
        # the importer's re-description check off it (#331).
        gap_import = importer.import_fetch(
            session,
            gap_raw,
            window_start=None,
            tail_before=overlap_start,
            notify_sign_changes=False,
        )
        sign_changes.extend(gap_import["sign_changes"])
        for key, value in gap_import.items():
            if isinstance(value, int):
                gap_stats[key] = gap_stats.get(key, 0) + value

    fetched = _fetch(start, None)

    raw = service._archive_payload(session, connection.id, fetched)
    payload = provider.account_set(fetched)  # what every check below reads (#688)

    stats = importer.import_fetch(
        session, raw, window_start=start, tail_before=overlap_start, notify_sign_changes=False
    )
    sign_changes.extend(stats.pop("sign_changes"))
    # The sync's counts cover every page it fetched (#490): a first sync is
    # paged too, so counting only the final page would report its history as
    # nothing imported. Per-fetch account counts are not summed.
    for key, value in gap_stats.items():
        if key in stats and key not in service._PER_FETCH_COUNTS:
            stats[key] += value
        elif key == "split_backing_attached" and value:
            stats[key] = value  # reported only when nonzero (#627)
    stats["sign_changes"] = sign_changes
    gaps: dict[str, Any] = (
        {
            "gap_windows": len(gap_windows),
            "gap_stats": gap_stats,
            # The sync's older pages (#490): the map re-import needs them,
            # or a first sync's history beyond its final page never reaches
            # an account mapped afterwards.
            "gap_raw_fetch_ids": gap_raw_ids,
        }
        if gap_windows
        else {}
    )
    return Synced(
        raw=raw,
        payload=payload,
        stats=stats,
        window_start=start,
        complete_account_list=True,
        audit={
            # The window the live fetch covered: wider than the resync
            # overlap while an older pending is still open (#282).
            "window_start": start.isoformat(),
            # Where the overlap starts: rows before it were reachable only
            # through the widening, and re-described copies there were
            # skipped (#331), one entry each in "redescribed".
            "overlap_start": overlap_start.isoformat(),
            **gaps,
        },
        result={k: v for k, v in gaps.items() if k != "gap_raw_fetch_ids"},
        repair=lambda feed_health: _repair_outages(
            session,
            connection,
            feed_health,
            access_url=access_url,
            window_start=start,
            client=client,
        ),
    )


def _repair_outages(
    session: "Session",
    connection: Connection,
    feed_health: dict[str, Any],
    *,
    access_url: str,
    window_start: date,
    client: httpx.Client | None,
) -> dict[str, Any] | None:
    """Re-fetch what an outage left behind (#481): the accounts whose balance
    date moved forward from before this sync's window (``feed_health``'s
    ``repairs``, carried from earlier syncs until done). One focused fetch
    from the earliest owed date, a day early for overlap, to a day into this
    sync's window, never further back than the Bridge serves. On a full
    budget or a transport error the repairs stay owed in the block, so the
    next sync tries again."""
    from purser.feed import service

    owed: dict[str, str] = dict(feed_health.get("repairs") or {})
    if not owed:
        return None
    # The Bridge's reach counts back from now: the UTC frame, like the sync
    # window (decision 105).
    today = datetime.now(UTC).date()
    floor = today - timedelta(days=simplefin.BRIDGE_MAX_RANGE_DAYS - 1)
    wanted = min(date.fromisoformat(d) for d in owed.values()) - timedelta(days=1)
    start = max(wanted, floor)
    end = window_start + timedelta(days=1)
    external_ids = sorted(owed)
    paths = sorted(
        session.execute(
            select(Account.path).where(
                Account.connection_id == connection.id, Account.external_id.in_(external_ids)
            )
        ).scalars()
    )
    report: dict[str, Any] = {
        "accounts": [str(p) for p in paths],
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    if wanted < floor:
        # Older than the Bridge reaches: those rows need a manual import.
        report["unreachable_before"] = floor.isoformat()
    needed = len(service.pages(start, end))
    if (
        service._fetches_today(session, connection.id) + needed
        > simplefin.BRIDGE_MAX_FETCHES_PER_DAY
    ):
        report["deferred"] = "rate_budget"
        return report
    provider = PROVIDER
    try:
        with session.begin_nested():
            raws, stats = service._refetch_window(
                session,
                connection,
                access_url=access_url,
                start=start,
                end=end,
                external_ids=external_ids,
                client=client,
            )
    except provider.error as exc:
        service.log.warning(
            "gap repair fetch failed", connection_id=str(connection.id), error=str(exc)
        )
        report["deferred"] = "fetch_error"
        return report
    feed_health["repairs"] = {}
    report["raw_fetch_id"] = str(raws[-1].id)
    report["pages"] = len(raws)
    report.update(
        {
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
        }
    )
    if stats.get("split_backing_attached"):
        report["split_backing_attached"] = stats["split_backing_attached"]
    return report


class SimpleFin:
    """The SimpleFIN provider (``purser.feed.providers.Provider``)."""

    name = NAME
    error: type[Exception] = simplefin.SimpleFinError
    # Signed in again at the Bridge; one connection holds many logins.
    login_fix = "bridge"
    supports_refetch = True
    one_login = False

    def sync(
        self, session: "Session", connection: Connection, *, client: httpx.Client | None
    ) -> Synced:
        return _sync(session, connection=connection, client=client)

    def credential(self, connection: Connection) -> str:
        if connection.credential_enc is None:
            raise ValueError("the connection has no access URL")
        return crypto.decrypt(connection.credential_enc)

    def fetch(
        self,
        credential: str,
        *,
        start: date | None,
        end: date | None,
        include_pending: bool = True,
        accounts: list[str] | None = None,
        client: httpx.Client | None = None,
    ) -> dict[str, Any]:
        # Through the module attribute, at call time: the protocol client is
        # the one place a SimpleFIN request is made.
        return simplefin.fetch_accounts(
            credential,
            start=start,
            end=end,
            include_pending=include_pending,
            accounts=accounts,
            client=client,
        )

    def verify_payload(
        self, connection: Connection, *, client: httpx.Client | None
    ) -> tuple[dict[str, Any], bool]:
        return simplefin.fetch_accounts(
            self.credential(connection), include_pending=False, balances_only=True, client=client
        ), True

    def account_set(self, payload: dict[str, Any]) -> dict[str, Any]:
        return payload  # the AccountSet is the account set (envelope reads v1 too)

    def row_identities(self, sf_account: dict[str, Any], *, mirror: bool = False) -> list[str]:
        return row_identities(sf_account, mirror=mirror)

    def mirror_identities(self, sf_account: dict[str, Any]) -> list[str | None]:
        return mirror_identities(sf_account)


PROVIDER = SimpleFin()
