"""Guarded feed-row purge + archive replay (issue #172, decision 45).

Remediation pair for feed data that imported wrong (e.g. a sign-inverted
stream, issue #170) and needs re-deriving from the archive:

- ``purge-feed-rows``: delete an account's FEED-ORIGIN ledger rows
  (``origin='import' AND source_fetch_id IS NOT NULL`` — never QIF, manual,
  agent, or system rows), any status, so their content hashes stop
  squatting identity. Dry-run by default; ``--yes`` executes in ONE
  transaction, mirroring ``account_delete``'s guarded pattern.
- ``replay-archive``: re-import a connection's archived payloads oldest
  first via ``importer.import_fetch(raw, window_start=None, replay=True)``
  — §7's "ledger is a projection of the archive" made operational.
  Content-hash idempotent, so it is safe to run repeatedly; with the
  account's ``feed_invert`` now set, purged rows re-land with corrected
  signs and their ORIGINAL hashes (hash-on-raw, decision 43). Ledger rows
  only: reported balances and holdings snapshots describe the moment each
  fetch was made, which the live sync recorded, so a replay writes neither
  (#328).

A replay re-imports under the CURRENT mapping only, so the purge first works
out which of its rows a replay can rebuild (#786): a row an earlier feed
delivered (the account's feed was replaced, decision 134, or it has none
now) is refused unless the operator keeps those rows or deletes them
knowingly.

``raw_fetches`` is NEVER touched — the archive stays whole and re-derivable.
It is only read, and only for rows whose own stored facts cannot prove
which bank account delivered them.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date as date_type
from decimal import Decimal
from typing import Any, Literal

import typer
from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased, selectinload

from purser import audit, balances, events, splits, transfers, voids
from purser import ledger as ledger_service
from purser.admin.account_delete import (
    _live_linked_transfers_touching,
    delete_preview,
    guarded_delete,
)
from purser.core import ledger as core
from purser.db import id_in
from purser.feed.providers import simplefin as simplefin_provider
from purser.models import (
    Account,
    Connection,
    Position,
    PositionEvent,
    Posting,
    RawFetch,
    Transaction,
)

_PGDUMP_BANNER = "⚠  This hard-deletes ledger rows and is IRREVERSIBLE. Run `pg_dump` first.\n"


class RepairRefused(Exception):
    """A structural precondition rejects the repair (-> exit 1)."""


def resolve_purge_account(session: Session, ref: str) -> Account:
    account = ledger_service.resolve_account(session, ref)  # LedgerError -> caller
    if account.is_virtual:
        raise RepairRefused(f"{account.path} is a category, not a real account")
    if account.closed_at is not None:
        raise RepairRefused(f"{account.path} is closed; reopen it before purging bank transactions")
    return account


def _doomed_feed_tx_ids(
    session: Session, account_id: uuid.UUID, since: date_type | None
) -> list[uuid.UUID]:
    """Feed-origin transactions with a posting on the account — ANY status
    (voided merge originals still squat their content hashes, and replay
    must be able to re-land every row)."""
    stmt = (
        select(Posting.transaction_id)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(
            Posting.account_id == account_id,
            Transaction.origin == "import",
            Transaction.source_fetch_id.is_not(None),
        )
        .distinct()
    )
    if since is not None:
        stmt = stmt.where(Transaction.date >= since)
    return list(session.execute(stmt).scalars())


# What the operator chose for rows an earlier feed delivered (#786):
# "refuse" (the default) refuses the purge when there are any, "keep" purges
# only the rows a replay rebuilds, "include" deletes them knowingly.
EarlierFeeds = Literal["refuse", "keep", "include"]


@dataclass
class _FeedRow:
    """The stored facts of one feed row the classification reads."""

    content_hash: str | None
    superseded_by: uuid.UUID | None
    status: str
    date: date_type
    description: str | None
    source_fetch_id: uuid.UUID
    connection_id: uuid.UUID | None
    amounts: set[Decimal]


def _feed_rows(
    session: Session, account_id: uuid.UUID, ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, _FeedRow]:
    """The facts of these feed rows, with their amounts on the account. One
    query; a row without a posting on the account is left out."""
    wanted = list(ids)
    rows: dict[uuid.UUID, _FeedRow] = {}
    if not wanted:
        return rows
    result = session.execute(
        select(
            Transaction.id,
            Transaction.content_hash,
            Transaction.superseded_by,
            Transaction.status,
            Transaction.date,
            Transaction.description,
            Transaction.source_fetch_id,
            RawFetch.connection_id,
            Posting.amount,
        )
        .join(Posting, Posting.transaction_id == Transaction.id)
        .join(RawFetch, RawFetch.id == Transaction.source_fetch_id)
        .where(id_in(Transaction.id, wanted), Posting.account_id == account_id)
    )
    for tx_id, hash_, successor, status, on, text, fetch_id, conn_id, amount in result:
        assert fetch_id is not None  # the inner join on raw_fetches holds it
        row = rows.get(tx_id)
        if row is None:
            rows[tx_id] = _FeedRow(
                hash_, successor, status, on, text, fetch_id, conn_id, {Decimal(amount)}
            )
        else:
            row.amounts.add(Decimal(amount))
    return rows


def _identity_holder(
    session: Session, account_id: uuid.UUID, rows: dict[uuid.UUID, _FeedRow], tx_id: uuid.UUID
) -> _FeedRow | None:
    """The row carrying ``tx_id``'s bank line. A row whose identity moved on
    (a pending its posted copy superseded, #282; an original an unlink or
    un-split resurrected as a clone) has no content hash; its successor
    carries the hash, delivered by the same bank account. None when the
    chain reaches no hash on this account."""
    seen: set[uuid.UUID] = set()
    current: uuid.UUID | None = tx_id
    while current is not None and current not in seen:
        seen.add(current)
        row = rows.get(current)
        if row is None:
            row = _feed_rows(session, account_id, [current]).get(current)
            if row is None:
                return None
            rows[current] = row
        if row.content_hash is not None:
            return row
        current = row.superseded_by
    return None


def _proven_by_row(row: _FeedRow, external_id: str) -> bool:
    """True when the row's own stored facts prove that ``external_id``
    delivered it: its content hash recomputes from them under that bank
    account (the recipe of ``importer._row_hashes``, occurrence 1, the raw
    sign or the inverted one, decision 43). The hash is keyed, so a match is
    proof; a miss (an edited pending, a second identical row, an earlier
    bank account) proves nothing and the archive decides."""
    for amount in row.amounts:
        for raw in (amount, -amount):
            candidate = simplefin_provider.content_identity(
                external_id=external_id,
                on=row.date,
                amount=raw,
                description=row.description or "",
            )
            if candidate == row.content_hash:
                return True
    return False


def _hashes_in_fetch(session: Session, fetch_id: uuid.UUID, external_id: str) -> set[str]:
    """The identities ``external_id`` delivered in one archived fetch,
    computed by the importer's own recipe (occurrences included). Read only,
    like every reader of the archive; a payload whose ids collide delivers
    nothing for that id, as the importer skips it."""
    from purser.feed import envelope, importer, providers

    raw = session.get(RawFetch, fetch_id)
    if raw is None:  # pragma: no cover - a foreign key holds it
        return set()
    payload = envelope.load(raw)  # the fetch's account set (#688)
    if external_id in envelope.duplicate_account_ids(payload):
        return set()
    for sf_account in payload.get("accounts", []):
        if str(sf_account.get("id")) == external_id:
            return set(importer._row_hashes(sf_account, providers.of_fetch(raw)))
    return set()


def _earlier_feed_rows(
    session: Session, account: Account, doomed: list[uuid.UUID]
) -> list[uuid.UUID]:
    """The doomed rows a replay cannot rebuild (#786): an earlier feed
    delivered them. ``replay-archive`` re-imports ONE connection's archive
    under the CURRENT mapping, so it re-lands a row only when the bank
    account that delivered it is the one feeding this account now, on that
    connection. A row from a bank account the account took before its feed
    was replaced (decision 134), or from any feed when the account has none
    now, stays in the archive but never comes back.

    Cheapest first: the row's fetch names its connection; on the account's
    own connection the row's stored date, amount and description recompute
    its content hash under the current bank account, which proves most rows
    of an account that never changed feeds without opening the archive. Only
    the rest are looked up in the payload of the fetch that delivered them,
    one decryption per distinct fetch."""
    if not doomed:
        return []
    external_id, connection_id = account.external_id, account.connection_id
    if external_id is None or connection_id is None:
        return sorted(doomed)  # no feed now: a replay re-lands none of them
    rows = _feed_rows(session, account.id, doomed)
    earlier: list[uuid.UUID] = []
    unproven: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {}  # fetch -> rows
    for tx_id in doomed:
        own = rows.get(tx_id)
        if own is None:  # pragma: no cover - doomed rows post to the account
            continue
        holder = _identity_holder(session, account.id, rows, tx_id)
        if holder is None:
            # No identity left anywhere (its successor is gone): a void row
            # moves no money, so only its connection is judged; a live one is
            # never assumed rebuildable.
            if own.status != "void" or own.connection_id != connection_id:
                earlier.append(tx_id)
        elif holder.connection_id != connection_id:
            earlier.append(tx_id)
        elif not _proven_by_row(holder, external_id):
            assert holder.content_hash is not None
            unproven.setdefault(holder.source_fetch_id, []).append((tx_id, holder.content_hash))
    for fetch_id, members in unproven.items():
        delivered = _hashes_in_fetch(session, fetch_id, external_id)
        earlier.extend(tx_id for tx_id, hash_ in members if hash_ not in delivered)
    return sorted(earlier)


def _earlier_feed_span(session: Session, earlier: list[uuid.UUID]) -> tuple[str, str] | None:
    if not earlier:
        return None
    first, last = session.execute(
        select(func.min(Transaction.date), func.max(Transaction.date)).where(
            id_in(Transaction.id, earlier)
        )
    ).one()
    return first.isoformat(), last.isoformat()


def _select_doomed(
    session: Session,
    account: Account,
    since: date_type | None,
    earlier_feeds: EarlierFeeds,
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """The rows this purge deletes and the rows an earlier feed delivered
    among the account's feed rows (#786). ``keep`` leaves the latter out of
    the former; ``refuse`` and ``include`` delete what they always did, and
    the caller refuses ``refuse`` when there are any."""
    doomed = _doomed_feed_tx_ids(session, account.id, since)
    earlier = _earlier_feed_rows(session, account, doomed)
    if earlier_feeds == "keep" and earlier:
        kept = set(earlier)
        doomed = [tx_id for tx_id in doomed if tx_id not in kept]
    return doomed, earlier


def _earlier_feeds_refusal(
    session: Session, account: Account, earlier: list[uuid.UUID]
) -> RepairRefused:
    span = _earlier_feed_span(session, earlier)
    assert span is not None
    now = (
        "it takes no feed now"
        if account.external_id is None
        else "a replay re-imports only the bank account that feeds it now"
    )
    return RepairRefused(
        f"{account.path}: {len(earlier)} bank transaction(s) dated {span[0]} to {span[1]} came "
        f"from a bank account that no longer feeds this account ({now}), so a replay cannot "
        "rebuild them; the archive keeps them. Pass --keep-earlier-feeds to purge only the rows a "
        "replay rebuilds, --include-earlier-feeds to delete them anyway, or narrow the purge "
        f"with --since: {_sample(earlier)}"
    )


def _merge_transfers_touching_doomed(
    session: Session, account: Account, doomed: list[uuid.UUID]
) -> list[Transaction]:
    """Live merge-created transfers whose linked originals include a doomed
    row — they must unlink first so the counterpart's bank line survives on
    its own account."""
    if not doomed:
        return []
    doomed_set = set(doomed)
    result = []
    for t in _live_linked_transfers_touching(session, account.id):
        child_ids = set(
            session.execute(
                select(Transaction.id).where(
                    Transaction.superseded_by == t.id, Transaction.status == "void"
                )
            ).scalars()
        )
        if child_ids & doomed_set:
            result.append(t)
    return result


def _correction_chains(
    session: Session, doomed: list[uuid.UUID]
) -> dict[uuid.UUID, list[Transaction]]:
    """Every doomed row a correction names (a reversal's ``reverses_id``),
    with the rows of its chain after it — reversals and replacements, in the
    order they were made. One recursive walk forward from all doomed rows.

    Purging such an original alone NULLs its reversal's lineage: the
    replacement stays a live head beside the row the replay re-lands, and
    the account counts that money twice."""
    if not doomed:
        return {}
    base = select(Transaction.id.label("id"), Transaction.reverses_id.label("root")).where(
        id_in(Transaction.reverses_id, doomed)
    )
    chain = base.cte("correction_chain", recursive=True)
    later = aliased(Transaction)
    chain = chain.union_all(select(later.id, chain.c.root).where(later.reverses_id == chain.c.id))
    pairs = session.execute(select(chain.c.root, chain.c.id)).all()
    if not pairs:
        return {}
    rows = {
        t.id: t
        for t in session.execute(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(id_in(Transaction.id, {row_id for _root, row_id in pairs}))
        ).scalars()
    }
    chains: dict[uuid.UUID, list[Transaction]] = {}
    for root, row_id in pairs:
        chains.setdefault(root, []).append(rows[row_id])
    for members in chains.values():
        members.sort(key=lambda t: (t.created_at, t.id))
    return chains


def _person_corrected(chains: dict[uuid.UUID, list[Transaction]]) -> list[uuid.UUID]:
    """The doomed rows whose correction a person (or an agent) made: purging
    the chain drops that choice, which the replay cannot bring back."""
    people = {core.Origin.HUMAN.value, core.Origin.AGENT.value}
    return sorted(
        root for root, members in chains.items() if any(t.origin in people for t in members)
    )


def _chains_elsewhere(
    chains: dict[uuid.UUID, list[Transaction]], account_id: uuid.UUID
) -> list[uuid.UUID]:
    """Chains with a leg on another real account (a conversion to a transfer
    in place): deleting them would take that account's leg too."""
    return sorted(
        root
        for root, members in chains.items()
        if any(
            not p.account.is_virtual and p.account_id != account_id
            for t in members
            for p in t.postings
        )
    )


def _sample(ids: list[uuid.UUID]) -> str:
    shown = ", ".join(str(i) for i in ids[:5])
    return shown + (f" (+{len(ids) - 5} more)" if len(ids) > 5 else "")


TRADE_LINK_RECIPE = (
    "to purge it: (1) reopen the position if it is closed (PATCH /positions/<id> "
    "closed=false, or MCP reopen_position); (2) if the account's holdings come from the "
    "feed, switch it to manual (holdings_source=manual); (3) reverse the trade "
    "(POST /position-events/<id>/reverse, or MCP reverse_position_event), which gives the "
    "row its category back; (4) purge with --include-corrections, which takes the row's "
    "whole correction chain; (5) replay the archive (replay-archive); (6) record the trade "
    "again, linking the re-imported row (transaction_id)"
)


def _trade_links(session: Session, doomed: list[uuid.UUID]) -> list[str]:
    """The doomed rows a securities trade linked as its cash (decision 103),
    each described with its trade. Such a trade is undone through the row's
    correction chain, so deleting the row (and NULLing that chain's lineage)
    would leave it impossible to reverse: the purge refuses them until the
    trade is reversed, which frees the row."""
    claimed = set(doomed) & ledger_service.trade_cash_lineage_set(session)
    # A merge's record (#1042) carries a system leg on equity.split_clearing,
    # not a trade's cash: the purge unmerges it first (A8).
    from purser import merges

    claimed -= set(merges.merge_of_rows(session, list(claimed)))
    described: list[str] = []
    for tx_id in sorted(claimed):
        head = session.get(Transaction, tx_id)
        while head is not None:
            later = session.execute(
                select(Transaction).where(Transaction.reverses_id == head.id)
            ).scalar_one_or_none()
            if later is None:
                break
            head = later
        # The trade names the head, or Purser's own cash row that a feed
        # row took over at import (voided into it, #408).
        named = (
            {head.id}
            | set(
                session.execute(
                    select(Transaction.id).where(
                        Transaction.superseded_by == head.id, Transaction.status == "void"
                    )
                ).scalars()
            )
            if head is not None
            else set()
        )
        trade = (
            session.execute(
                select(PositionEvent, Position)
                .join(Position, Position.id == PositionEvent.position_id)
                .where(
                    PositionEvent.transaction_id.in_(named),
                    PositionEvent.reverses_id.is_(None),
                )
            ).first()
            if named
            else None
        )
        if trade is None:
            described.append(f"bank transaction {tx_id} is a securities trade's cash")
            continue
        event, position = trade
        described.append(
            f"bank transaction {tx_id} is the cash of the {position.symbol} {event.kind} of "
            f"{format(event.quantity.normalize(), 'f')} on {event.occurred_on.isoformat()} "
            f"(position event {event.id})"
        )
    return described


def purge_preflight(
    session: Session,
    account: Account,
    since: date_type | None,
    earlier_feeds: EarlierFeeds = "refuse",
) -> dict[str, Any]:
    doomed, earlier = _select_doomed(session, account, since, earlier_feeds)
    span = _earlier_feed_span(session, earlier)
    chains = _correction_chains(session, doomed)
    status_counts: dict[str, int] = {}
    matches = 0
    if doomed:
        status_counts = dict(
            session.execute(
                select(Transaction.status, func.count())
                .where(id_in(Transaction.id, doomed))
                .group_by(Transaction.status)
            ).all()
        )
    # The guarded delete's own statements, read as counts (issue #924): a
    # removal the apply cannot bind fails here first. The doomed set the
    # apply deletes: the rows with their correction chains.
    corrections = sorted({t.id for members in chains.values() for t in members} - set(doomed))
    preview = delete_preview(session, doomed + corrections)
    matches = preview["matches_deleted"]
    return {
        "path": account.path,
        "since": since.isoformat() if since else None,
        "doomed_count": len(doomed),
        "status_counts": status_counts,
        "merge_transfers": len(_merge_transfers_touching_doomed(session, account, doomed)),
        "matches": matches,
        "trade_links": len(_trade_links(session, doomed)),
        # Corrected feed rows: refused unless --include-corrections, which
        # purges each whole chain (the replay re-lands the bank's row only).
        "corrected": len(chains),
        "correction_rows": sum(len(members) for members in chains.values()),
        "person_corrected": [str(root) for root in _person_corrected(chains)],
        "corrections_elsewhere": [str(root) for root in _chains_elsewhere(chains, account.id)],
        # Rows an earlier feed delivered (#786): a replay cannot rebuild them.
        # Refused by default; kept (left out of doomed_count) or deleted on
        # the operator's choice.
        "earlier_feeds": earlier_feeds,
        "earlier_feed_rows": len(earlier),
        "earlier_feed_dates": list(span) if span else None,
        "earlier_feed_sample": [str(tx_id) for tx_id in earlier[:5]],
        # Voids of these rows (decision 174) the purge keeps, by the
        # original's hash, for the replay to apply again; a posted void is a
        # correction, so it is purged only with --include-corrections.
        "voids_kept": voids.kept_count(
            session, doomed + [t.id for members in chains.values() for t in members]
        ),
    }


def execute_purge(
    session: Session,
    account: Account,
    *,
    since: date_type | None,
    actor_token_id: uuid.UUID | None,
    include_corrections: bool = False,
    earlier_feeds: EarlierFeeds = "refuse",
) -> dict[str, Any]:
    """Delete the account's feed-origin rows in ONE transaction (caller
    commits). Mirrors ``account_delete.execute_delete``'s ordering.

    Refused (``RepairRefused``) while a securities trade holds one of them as
    its cash, and while one was corrected (a reversal names it) unless
    ``include_corrections``: then each corrected row goes with its whole
    correction chain, so nothing of it stands beside the row the replay
    re-lands. A chain with a leg on another real account is refused either
    way.

    Refused too while an earlier feed delivered one of them (#786: a replay
    re-imports only the bank account that feeds the account now), unless
    ``earlier_feeds`` is ``keep`` (those rows stay, and only what a replay
    rebuilds is purged) or ``include`` (they are deleted knowingly)."""
    from purser.holdings import projection

    # The account lock a sale takes (lock_position) comes first, so a sale
    # linking one of these rows and this purge exclude each other: the purge
    # sees the committed link (and refuses), or the sale waits and then finds
    # its row gone. Taken before mark_dirty, like every holdings writer.
    account = projection.lock_account(session, account.id)
    doomed, earlier = _select_doomed(session, account, since, earlier_feeds)
    linked = _trade_links(session, doomed)
    if linked:
        raise RepairRefused(f"{account.path}: " + "; ".join(linked) + "; " + TRADE_LINK_RECIPE)
    chains = _correction_chains(session, doomed)
    elsewhere = _chains_elsewhere(chains, account.id)
    if elsewhere:
        raise RepairRefused(
            f"{account.path}: {len(elsewhere)} corrected bank transaction(s) were converted to a "
            "transfer, so their correction posts to another real account; convert them back "
            f"to a category first: {_sample(elsewhere)}"
        )
    if chains and not include_corrections:
        raise RepairRefused(
            f"{account.path}: {len(chains)} bank transaction(s) were corrected after import (a "
            "recategorization, a rule, a trade's link); purging the original alone leaves its "
            "correction standing beside the row the replay re-lands, counted twice. Pass "
            "--include-corrections to purge each whole correction chain (a person's "
            f"correction is then lost and must be made again): {_sample(sorted(chains))}"
        )
    if earlier and earlier_feeds == "refuse":
        raise _earlier_feeds_refusal(session, account, earlier)
    chain_ids = [t.id for members in chains.values() for t in members]
    if doomed:
        earliest = session.execute(
            select(func.min(Transaction.date)).where(id_in(Transaction.id, doomed + chain_ids))
        ).scalar_one()
        if earliest is not None:
            balances.mark_dirty(session, earliest)

    # 1. Unlink live merge-transfers whose originals include doomed rows: the
    # counterpart's bank row resurrects on its surviving account carrying its
    # content_hash; the feed-origin clone landing here rejoins the doomed set.
    transfers_unlinked = 0
    for t in _merge_transfers_touching_doomed(session, account, doomed):
        transfers.unlink_transfer(session, transfer_id=t.id, token=None)
        transfers_unlinked += 1
    # A split whose backing rows include doomed rows (decision 118) is removed
    # the same way: its backing rows come back (the clone landing here rejoins
    # the doomed set), so the replay re-lands them beside no split leg.
    doomed_set = set(doomed)
    # A merge whose record rows include doomed rows (#1042 A8) is undone
    # first: the split entries wait again, and the replay re-merges them by
    # bank identity (``merges.remerge_after_replay``).
    from purser import merges

    merges.unmerge_for_purge(session, account_ids={account.id}, row_ids=doomed_set)
    for t in splits.splits_touching(session, account.id):
        if {b.id for b in splits.current_backers(session, t)} & doomed_set:
            splits.unsplit_transaction(session, tx_id=t.id, token=None)
    session.flush()

    # Re-query after unlinking (the clones carry their originals' bank lines,
    # so an earlier feed's row kept above stays kept).
    doomed, _earlier = _select_doomed(session, account, since, earlier_feeds)
    chains = _correction_chains(session, doomed)
    corrections = sorted({t.id for members in chains.values() for t in members} - set(doomed))

    # 2-4. Matches, lineage pointers on survivors (position
    # events included), postings and the transactions themselves — the
    # shared guarded delete.
    deleted = guarded_delete(session, doomed + corrections)
    tx_deleted = deleted["transactions_deleted"]
    summary = {
        "path": account.path,
        "since": since.isoformat() if since else None,
        "transfers_unlinked": transfers_unlinked,
        "corrected_purged": len(chains),
        "correction_rows_purged": len(corrections),
        "person_corrected": [str(root) for root in _person_corrected(chains)],
        "earlier_feeds": earlier_feeds,
        # Kept with "keep", deleted with "include" (#786).
        "earlier_feed_rows": len(earlier),
        **deleted,
    }
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="account.purge_feed_rows",
        entity_type="account",
        entity_id=account.id,
        before=summary,
    )
    events.emit(
        session,
        type_="account.feed_rows_purged",
        entity_type="account",
        entity_id=account.id,
        payload={"path": account.path, "transactions_deleted": tx_deleted},
    )
    session.flush()
    return summary


def replay_plan(
    session: Session, connection_ref: str, since: date_type | None
) -> tuple[Connection, list[uuid.UUID]]:
    try:
        connection_id = uuid.UUID(connection_ref)
    except ValueError as exc:
        raise RepairRefused(f"{connection_ref!r} is not a connection UUID") from exc
    connection = session.get(Connection, connection_id)
    if connection is None:
        raise RepairRefused(f"connection {connection_ref} not found")
    stmt = (
        select(RawFetch.id)
        .where(RawFetch.connection_id == connection.id, RawFetch.bank_link_check.is_(False))
        .order_by(RawFetch.fetched_at.asc(), RawFetch.id.asc())
    )
    if since is not None:
        stmt = stmt.where(func.date(RawFetch.fetched_at) >= since)
    return connection, list(session.execute(stmt).scalars())


def execute_replay(
    session: Session, fetch_ids: list[uuid.UUID], *, actor_token_id: uuid.UUID | None
) -> dict[str, int]:
    """Re-import archived payloads oldest-first, committing per fetch so an
    interrupted replay keeps its progress (idempotent — a re-run skips).
    ``replay=True``: ledger rows only, no reported balances or holdings (#328)."""
    from purser.feed import importer

    totals: dict[str, int] = {}
    for fetch_id in fetch_ids:
        raw = session.get(RawFetch, fetch_id)
        if raw is None:  # pragma: no cover - ids come from the plan query
            continue
        stats = importer.import_fetch(session, raw, window_start=None, replay=True)
        for key, value in stats.items():
            if isinstance(value, int):  # counts; the re-described rows list is not one
                totals[key] = totals.get(key, 0) + value
        session.commit()
    totals["fetches_replayed"] = len(fetch_ids)
    if fetch_ids:
        # Replayed rows may predate an account's horizon (decision 123).
        from purser import starting_balance

        starting_balance.reseat_all(session)
        connection_id = session.execute(
            select(RawFetch.connection_id).where(RawFetch.id == fetch_ids[0])
        ).scalar_one()
        # A merge a purge undid is made again by its rows' bank identity
        # (#1042 A8), once every row is back.
        from purser import merges
        from purser.models import Account

        remade = merges.remerge_after_replay(
            session,
            account_ids=list(
                session.execute(
                    select(Account.id).where(Account.connection_id == connection_id)
                ).scalars()
            ),
        )
        if remade:
            totals["merges_remade"] = remade
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="connection.replay_archive",
            entity_type="connection",
            entity_id=connection_id,
            after=totals,
        )
        session.commit()
    return totals


# --------------------------------------------------------------------------
# CLI orchestration (thin shells around the service functions above)
# --------------------------------------------------------------------------


def run_purge(
    ref: str,
    *,
    since: date_type | None,
    execute: bool,
    include_corrections: bool = False,
    earlier_feeds: EarlierFeeds = "refuse",
) -> None:
    """Entry point for `purser admin purge-feed-rows`."""
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        try:
            account = resolve_purge_account(session, ref)
        except ledger_service.LedgerError as exc:  # not found, or a malformed path (#214)
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        except RepairRefused as exc:
            typer.echo(f"refused: {exc}", err=True)
            raise typer.Exit(1) from exc

        plan = purge_preflight(session, account, since, earlier_feeds)
        typer.echo(f"Account: {plan['path']}  (since: {plan['since'] or 'all history'})")
        typer.echo(f"  feed-origin transactions to delete: {plan['doomed_count']}")
        if plan["status_counts"]:
            by_status = ", ".join(f"{s}={n}" for s, n in sorted(plan["status_counts"].items()))
            typer.echo(f"    by status: {by_status}")
        if plan["earlier_feed_rows"]:
            first, last = plan["earlier_feed_dates"]
            verb = {
                "refuse": "refused without --keep-earlier-feeds or --include-earlier-feeds",
                "keep": "kept: not deleted, not counted above",
                "include": "deleted with the rest: a replay does not bring them back",
            }[earlier_feeds]
            typer.echo(
                f"  bank transactions an earlier feed delivered (a replay cannot rebuild them): "
                f"{plan['earlier_feed_rows']}, dated {first} to {last} ({verb})"
            )
            typer.echo("    e.g. " + ", ".join(plan["earlier_feed_sample"]))
        typer.echo(f"  linked transfers to unlink first: {plan['merge_transfers']}")
        typer.echo(f"  matches to delete: {plan['matches']}")
        if plan["trade_links"]:
            typer.echo(
                f"  bank transactions a securities trade holds as its cash: {plan['trade_links']} "
                "(the purge refuses them; --yes names each trade and the steps)"
            )
        if plan["corrected"]:
            verb = "purged with them" if include_corrections else "refused without"
            typer.echo(
                f"  bank transactions corrected after import: {plan['corrected']}, their "
                f"correction chains {plan['correction_rows']} more rows ({verb} "
                "--include-corrections)"
            )
            if plan["person_corrected"]:
                typer.echo(
                    "    corrected by a person or an agent (that choice is lost; make it "
                    "again after the replay): " + ", ".join(plan["person_corrected"])
                )
            if plan["corrections_elsewhere"]:
                typer.echo(
                    "    converted to a transfer (refused: convert back to a category "
                    "first): " + ", ".join(plan["corrections_elsewhere"])
                )
        if plan["voids_kept"]:
            typer.echo(
                f"  voided rows among them: {plan['voids_kept']} (each void is kept and "
                "applied again when replay-archive re-lands its row)"
            )
        typer.echo("  QIF/manual/agent rows: UNTOUCHED (feed-origin only)")
        typer.echo("  raw_fetches: UNTOUCHED (append-only archive stays whole)")
        if not execute:
            typer.echo("\nDry run — nothing changed. Re-run with --yes to execute.")
            return

        typer.echo(f"\n{_PGDUMP_BANNER}")
        try:
            summary = execute_purge(
                session,
                account,
                since=since,
                actor_token_id=None,
                include_corrections=include_corrections,
                earlier_feeds=earlier_feeds,
            )
        except RepairRefused as exc:
            typer.echo(f"refused: {exc}", err=True)
            raise typer.Exit(1) from exc
        session.commit()
        from purser import networth

        networth.consume_watermark()
        typer.echo(
            f"Purged {summary['path']}: {summary['transactions_deleted']} transactions, "
            f"{summary['postings_deleted']} postings, {summary['matches_deleted']} matches "
            f"({summary['transfers_unlinked']} transfers unlinked first; "
            f"{summary['correction_rows_purged']} correction rows of "
            f"{summary['corrected_purged']} corrected bank transactions; "
            f"{summary['voids_kept']} voids kept for the replay). "
            "Replay the archive to re-derive them."
        )
        if summary["earlier_feed_rows"]:
            done = "kept" if earlier_feeds == "keep" else "deleted; a replay does not rebuild them"
            typer.echo(f"{summary['earlier_feed_rows']} rows an earlier feed delivered: {done}.")


def run_replay(connection_ref: str, *, since: date_type | None, execute: bool) -> None:
    """Entry point for `purser admin replay-archive`."""
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        try:
            connection, fetch_ids = replay_plan(session, connection_ref, since)
        except RepairRefused as exc:
            typer.echo(f"refused: {exc}", err=True)
            raise typer.Exit(1) from exc

        typer.echo(
            f"Connection {connection.id}: {len(fetch_ids)} archived fetches to replay"
            f" (since: {since.isoformat() if since else 'all history'})"
        )
        if not execute:
            typer.echo("\nDry run — nothing changed. Re-run with --yes to execute.")
            return

        totals = execute_replay(session, fetch_ids, actor_token_id=None)
        from purser import networth

        networth.consume_watermark()
        summary_keys = (
            "imported",
            "skipped",
            "skipped_zero_amount",
            "skipped_before_feed_start",
            "skipped_masked_duplicate",
            "skipped_redescribed",
            "sign_changed",
            "skipped_sign_changed",
            "voids_reapplied",
        )
        rendered = ", ".join(f"{k}={totals.get(k, 0)}" for k in summary_keys)
        typer.echo(f"Replayed {totals['fetches_replayed']} fetches: {rendered}")
