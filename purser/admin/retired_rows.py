"""Guarded purge of rows no feed can rebuild: an import batch, or hand-entered
rows named by id (issues #284, #846, #847; DESIGN §7, decisions 72 and 171).

Rows with no source fetch outlive any archive: the removed Direct-to-Bank
ingest's (decision 25), every QIF/CSV/Quicken import's (decision 53 keeps
their ``source_fetch_id`` NULL), and every row a person or an agent typed.
``purge-feed-rows`` selects rows BY fetch and can never reach them, and no
other path may remove a posted row. This command does, by two selectors:

- ``--batch <created_at>``: an import's CREATION BATCH, every ``origin=
  'import'`` row with no source fetch that one import committed (they share
  that transaction's ``created_at``); on one account, or on every account
  with ``--all-accounts`` (a multi-account file is one batch). Listing the
  batches first, with the change-audit actions recorded at the same instant
  as a best-effort provenance hint (``qif.import``, ``quicken.import``), is
  how the operator tells one import from another before naming it.
- ``--row <id>``: a hand-entered row (``origin`` human or agent: an old-form
  opening balance, a patch or counter-entry) or an import row, named by the
  id of any row of its correction chain. A feed row (the archive rebuilds
  it: ``purge-feed-rows``), Purser's own entries (a starting balance, a
  reconciliation adjustment: ``withdraw-reconciliation``) and a schedule's
  instance are refused with the way that does apply.

What goes is the selection WITH EVERYTHING DERIVED FROM IT (the shared
removal engine, ``purser.admin.removal``): corrections with
``--include-corrections`` (recategorizations, conversions to a transfer,
whose other account's leg goes too), transfers merged only from selected
rows, clones and successors. Links to rows outside the selection are undone
with ``--unlink`` (an outside row merged into a removed transfer or backing a
removed split comes back on its own account; a transfer a selected row was
absorbed into reverts to the rows it was made from, decision 176; a bill a
removed row settled is expected again) or refused. Every selected row is hard-deleted whatever its
status, through the shared guarded delete, so its content hash is free for
the better import (decision 34), and the account's starting balance gives way
(decision 123): removing history from before it leaves every balance from its
horizon on, and so the bank comparison, unchanged.

Dry run by default: it prints what goes, what comes back, what it refuses and
why (every list whole with ``--full``, otherwise its first rows and how many
there are), and each account's balance change, starting balance and reconciliation
differences after. The apply run recomputes the plan under the account locks,
refuses when it no longer equals the preview, and rolls back when what it
executed differs from it. ``raw_fetches`` is never touched.
"""

import uuid
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date as date_type
from datetime import datetime
from decimal import Decimal
from typing import Any

import typer
from sqlalchemy import func, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, selectinload

from purser import audit, events, lineage, transfers
from purser import ledger as ledger_service
from purser.admin import opening_balances, removal
from purser.admin.feed_repair import RepairRefused
from purser.core import ledger as core
from purser.db import id_in
from purser.models import (
    Account,
    AccountReconciliation,
    AccountStartingBalance,
    AuditLog,
    Posting,
    Transaction,
)

# The only origin whose rows ever had a source fetch to lose. Rows of every
# other origin never had one, so a batch of them is not an import batch.
RETIRED_ORIGIN = "import"
# What --row may name: an import row with no fetch, or a row a person or an
# agent wrote. Everything else belongs to the feature that wrote it.
HAND_ORIGINS = frozenset({core.Origin.HUMAN.value, core.Origin.AGENT.value})
SAMPLE_ROWS = 10

_PGDUMP_BANNER = "⚠  This hard-deletes ledger rows and is IRREVERSIBLE. Run `pg_dump` first.\n"


def resolve_account(session: Session, ref: str) -> Account:
    account = ledger_service.resolve_account(session, ref)  # LedgerError -> caller
    if account.is_virtual:
        raise RepairRefused(f"{account.path} is a category, not a real account")
    if account.closed_at is not None:
        raise RepairRefused(f"{account.path} is closed; reopen it before purging retired rows")
    return account


def parse_batch(value: str) -> datetime:
    """A batch is named by its ``created_at`` exactly as the listing prints it
    (ISO 8601 with its UTC offset); a naive timestamp would be ambiguous."""
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise RepairRefused(f"{value!r} is not an ISO 8601 timestamp") from exc
    if stamp.tzinfo is None:
        raise RepairRefused(
            f"{value!r} has no UTC offset; copy the batch timestamp exactly as listed"
        )
    return stamp


def parse_row(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise RepairRefused(f"{value!r} is not a transaction id") from exc


def _batch_ids(account_id: uuid.UUID | None, batches: Sequence[datetime] | None) -> Any:
    """Ids of import rows with no source fetch, any status: on the account,
    or on any account when ``account_id`` is None."""
    stmt = select(Transaction.id).where(
        Transaction.origin == RETIRED_ORIGIN, Transaction.source_fetch_id.is_(None)
    )
    if account_id is not None:
        stmt = stmt.join(Posting, Posting.transaction_id == Transaction.id).where(
            Posting.account_id == account_id
        )
    if batches is not None:
        stmt = stmt.where(Transaction.created_at.in_(batches))
    return stmt.distinct()


# --------------------------------------------------------------------------
# Listing: creation batches
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Batch:
    created_at: datetime
    status_counts: dict[str, int]
    first_date: date_type
    last_date: date_type
    provenance: tuple[str, ...]  # change-audit actions at the same instant
    accounts: tuple[str, ...] = ()  # the real accounts its rows post to

    @property
    def rows(self) -> int:
        return sum(self.status_counts.values())


def list_batches(session: Session, account: Account | None) -> list[Batch]:
    """The batches of import rows with no source fetch on ``account`` (every
    account when None), oldest first."""
    ids = _batch_ids(account.id if account is not None else None, None)
    grouped = session.execute(
        select(
            Transaction.created_at,
            Transaction.status,
            func.count(),
            func.min(Transaction.date),
            func.max(Transaction.date),
        )
        .where(Transaction.id.in_(ids))
        .group_by(Transaction.created_at, Transaction.status)
        .order_by(Transaction.created_at)
    ).all()
    statuses: dict[datetime, dict[str, int]] = defaultdict(dict)
    spans: dict[datetime, tuple[date_type, date_type]] = {}
    for created_at, status, count, first, last in grouped:
        statuses[created_at][status] = int(count)
        lo, hi = spans.get(created_at, (first, last))
        spans[created_at] = (min(lo, first), max(hi, last))
    provenance: dict[datetime, set[str]] = defaultdict(set)
    paths: dict[datetime, set[str]] = defaultdict(set)
    if statuses:
        # Every audit row of a transaction carries its timestamp too (both
        # columns default to now()), so the import's own change rows sit at
        # the batch's instant. Per-row transaction.* rows are noise here,
        # except the one that names a move-opening-balances run (its
        # replacements are import rows of their own batch).
        for at, action in session.execute(
            select(AuditLog.at, AuditLog.action)
            .where(
                AuditLog.at.in_(list(statuses)),
                AuditLog.kind == audit.KIND_CHANGE,
                or_(
                    AuditLog.action.not_like("transaction.%"),
                    AuditLog.action == opening_balances.ACTION,
                ),
            )
            .distinct()
        ):
            provenance[at].add(action)
        if account is None:
            for created_at, path in session.execute(
                select(Transaction.created_at, Account.path)
                .join(Posting, Posting.transaction_id == Transaction.id)
                .join(Account, Account.id == Posting.account_id)
                .where(Transaction.id.in_(ids), Account.is_virtual.is_(False))
                .distinct()
            ):
                paths[created_at].add(str(path))
    return [
        Batch(
            created_at=created_at,
            status_counts=counts,
            first_date=spans[created_at][0],
            last_date=spans[created_at][1],
            provenance=tuple(sorted(provenance.get(created_at, set()))),
            accounts=tuple(sorted(paths.get(created_at, set()))),
        )
        for created_at, counts in statuses.items()
    ]


# --------------------------------------------------------------------------
# Plan: the selection, then the shared removal engine
# --------------------------------------------------------------------------


@dataclass
class RetiredPlan:
    account: Account | None  # None: every account (--all-accounts)
    batches: tuple[datetime, ...]
    row_ids: tuple[uuid.UUID, ...]
    removal: removal.RemovalPlan
    empty_batches: list[datetime] = field(default_factory=list)
    refused_rows: list[str] = field(default_factory=list)
    # Transfers that stay with a leg on a purged account no row backs (#948).
    unbacked: list["UnbackedLeg"] = field(default_factory=list)

    @property
    def scope(self) -> str:
        return self.account.path if self.account is not None else "every account"

    def counts(self) -> dict[str, int]:
        return self.removal.counts()

    def refusal(self, *, unlink: bool, include_corrections: bool = False) -> str | None:
        if not self.batches and not self.row_ids:
            return "name at least one batch (--batch) or row (--row) to purge"
        if self.empty_batches:
            missing = ", ".join(b.isoformat() for b in self.empty_batches)
            return f"no import rows without a source fetch of batch {missing} on {self.scope}"
        if self.refused_rows:
            return "; ".join(self.refused_rows)
        return self.removal.refusal(include_corrections=include_corrections, unlink=unlink)


def _row_seeds(
    session: Session, account: Account | None, row_ids: Sequence[uuid.UUID]
) -> tuple[set[uuid.UUID], list[str]]:
    """The correction roots of the named rows, and why any cannot be named."""
    seeds: set[uuid.UUID] = set()
    refused: list[str] = []
    present = set(
        session.execute(select(Transaction.id).where(id_in(Transaction.id, row_ids))).scalars()
    )
    for missing in [r for r in row_ids if r not in present]:
        refused.append(f"transaction {missing} not found")
    roots = lineage.correction_roots(session, [r for r in row_ids if r in present])
    adjustments = set(
        session.execute(
            select(AccountReconciliation.adjustment_tx_id).where(
                id_in(AccountReconciliation.adjustment_tx_id, roots.values())
            )
        ).scalars()
    )
    starting = set(
        session.execute(
            select(AccountStartingBalance.transaction_id).where(
                AccountStartingBalance.transaction_id.is_not(None)
            )
        ).scalars()
    )
    for named, root_id in roots.items():
        root = session.get(Transaction, root_id)
        assert root is not None
        if root.reverses_id is not None:
            # A reversal is no chain's start: it negates the row it names.
            # Name that row, so the operator re-runs with it.
            corrected = root.reverses_id
            first = lineage.correction_roots(session, [corrected])[corrected]
            chain = f" (its chain starts at {first})" if first != corrected else ""
            refused.append(
                f"row {named} is the reversal of row {corrected}{chain}; name that row with "
                "--row, and --include-corrections removes the reversal with it"
            )
            continue
        if root.origin == RETIRED_ORIGIN and root.source_fetch_id is not None:
            refused.append(
                f"row {named} is a bank-feed row; the feed archive rebuilds it, so it is "
                "removed with purge-feed-rows, never by id"
            )
            continue
        if root_id in adjustments:
            refused.append(
                f"row {named} is a reconciliation's adjustment; withdraw the reconciliation "
                "with purser admin withdraw-reconciliation"
            )
            continue
        if root.origin == core.Origin.SYSTEM.value and (
            root_id in starting or _posts_to(session, root_id, ledger_service.OPENING_PATH)
        ):
            refused.append(
                f"row {named} is the account's starting balance; remove it with "
                "DELETE /accounts/{id}/starting-balance (MCP set_starting_balance remove)"
            )
            continue
        if (
            root.origin != RETIRED_ORIGIN
            and root.origin not in HAND_ORIGINS
            and transfers.has_linked_originals(session, root_id)
        ):
            # A transfer Purser made from bank rows: unlinking gives them back.
            refused.append(
                f"row {named} is a transfer Purser made from rows it holds; unlink it "
                f"(POST /transactions/{root_id}/unlink-transfer) to give them back (a purge of "
                "the batch of a row it absorbed reverts it)"
            )
            continue
        if root.origin != RETIRED_ORIGIN and root.origin not in HAND_ORIGINS:
            refused.append(
                f"row {named} is Purser's own entry (origin {root.origin}); undo it through "
                "the feature that wrote it"
            )
            continue
        if root.schedule_id is not None:
            refused.append(
                f"row {named} is a schedule's instance; skip or reset it in the schedule instead"
            )
            continue
        if account is not None and not _posts_to(session, root_id, None, account.id):
            refused.append(f"row {named} does not post to {account.path}")
            continue
        seeds.add(root_id)
    return seeds, refused


def _batch_seeds(session: Session, rows: set[uuid.UUID]) -> tuple[set[uuid.UUID], list[str]]:
    """The seeds of the selected batches' rows: each taken back to the first
    row of its correction chain, as ``--row`` does. An import row that is
    itself a correction (``move-opening-balances`` writes its replacements
    as ``import``) is removed with the row it corrects, or not at all: alone,
    it would leave that row and its reversal standing with no replacement.
    So a batch whose rows correct rows outside the selection refuses, naming
    the batch that holds them (issue #953 review)."""
    roots = lineage.correction_roots(session, rows)
    outside = sorted({root for row, root in roots.items() if root != row and root not in rows})
    if not outside:
        return {roots[row] for row in rows}, []
    stamps = sorted(
        {
            stamp.isoformat()
            for stamp in session.execute(
                select(Transaction.created_at).where(id_in(Transaction.id, outside))
            ).scalars()
        }
    )
    return set(), [
        f"{len(outside)} row(s) of the selected batch(es) correct rows outside them (an "
        "opening balance move-opening-balances moved, for one); removed alone they would "
        "leave the rows they correct standing. Purge the batch that holds those rows with "
        f"--include-corrections instead: {', '.join(stamps[:5])}"
        + (f" (+{len(stamps) - 5} more)" if len(stamps) > 5 else "")
    ]


def _posts_to(
    session: Session, tx_id: uuid.UUID, path: str | None, account_id: uuid.UUID | None = None
) -> bool:
    query = select(Posting.id).join(Account, Account.id == Posting.account_id)
    query = query.where(Posting.transaction_id == tx_id)
    if path is not None:
        query = query.where(Account.path == path)
    if account_id is not None:
        query = query.where(Posting.account_id == account_id)
    return session.execute(query.limit(1)).first() is not None


@dataclass(frozen=True)
class UnbackedLeg:
    """A live transfer outside the purge with a leg on a purged account,
    dated inside the purged rows' dates there, that no row backs (#948):
    Purser made it from the other side's row (a conversion, a transfer rule)
    or a person typed it. It is not derived from the selection, so it stays;
    the replacement import brings this account's side of the same money
    again."""

    transfer_id: uuid.UUID
    account: str
    on: date_type
    amount: Decimal
    other: str
    remedy: str


def _unbacked_legs(session: Session, plan: removal.RemovalPlan) -> list[UnbackedLeg]:
    """Per real account the selected rows post to, the live transfers dated
    between the first and last of those rows whose leg on it no row backs
    (``transfers._open_transfer_legs``, the absorb pass's own reading). A
    transfer the plan removes, reverts or already names as staying is left
    out."""
    spans: dict[uuid.UUID, tuple[date_type, date_type]] = {}
    for seed in plan.seeds:
        row = plan.rows[seed]
        for account_id, _amount in row.legs:
            if plan.accounts[account_id].is_virtual:
                continue
            lo, hi = spans.get(account_id, (row.date, row.date))
            spans[account_id] = (min(lo, row.date), max(hi, row.date))
    listed = set(plan.rows) | {v.transfer.id for v in plan.kept_transfers}
    out: list[UnbackedLeg] = []
    for account_id in sorted(spans, key=lambda a: plan.accounts[a].path):
        lo, hi = spans[account_id]
        for leg in transfers._open_transfer_legs(session, account_id=account_id):
            transfer = leg.transfer
            if leg.account_id != account_id or transfer.id in listed:
                continue
            if not lo <= transfer.date <= hi:
                continue
            other = next(p for p in transfer.postings if p.account_id != account_id)
            out.append(
                UnbackedLeg(
                    transfer_id=transfer.id,
                    account=plan.accounts[account_id].path,
                    on=transfer.date,
                    amount=leg.amount,
                    other=other.account.path,
                    remedy=_unbacked_remedy(session, transfer, other.account.path),
                )
            )
    return sorted(out, key=lambda u: (u.account, u.on, u.transfer_id))


def _unbacked_remedy(session: Session, transfer: Transaction, other: str) -> str:
    """What to do about an unbacked leg when the new data carries that side."""
    if transfers.has_linked_originals(session, transfer.id):
        return (
            f"unlink it (POST /transactions/{transfer.id}/unlink-transfer), which gives the "
            "row it was made from back"
        )
    if transfer.origin in HAND_ORIGINS and transfer.reverses_id is None:
        return (
            f"remove it with --row {transfer.id}, unless the import's own row is absorbed into "
            "it (the import preview's overlapping_import warning says when it is not)"
        )
    return (
        f"give it a category instead of the transfer (PATCH /transactions/{transfer.id}), so "
        f"the {other} row stands alone"
    )


def plan_purge(
    session: Session,
    account: Account | None,
    batches: Sequence[datetime],
    *,
    row_ids: Sequence[uuid.UUID] = (),
) -> RetiredPlan:
    """What the purge would do, computed identically by dry run and apply.
    ``account=None`` selects the batches on every account."""
    seeds: set[uuid.UUID] = set()
    empty: list[datetime] = []
    if batches:
        found = session.execute(
            select(Transaction.id, Transaction.created_at).where(
                Transaction.id.in_(_batch_ids(account.id if account else None, batches))
            )
        ).all()
        present = {created_at for _, created_at in found}
        empty = [b for b in batches if b not in present]
        batch_seeds, refused = _batch_seeds(session, {row_id for row_id, _ in found})
        seeds |= batch_seeds
    else:
        refused = []
    if row_ids:
        named, refused_rows = _row_seeds(session, account, row_ids)
        seeds |= named
        refused += refused_rows
    planned = removal.plan_removal(session, seeds)
    return RetiredPlan(
        account=account,
        batches=tuple(batches),
        row_ids=tuple(row_ids),
        removal=planned,
        empty_batches=empty,
        refused_rows=refused,
        unbacked=_unbacked_legs(session, planned),
    )


# --------------------------------------------------------------------------
# Execute
# --------------------------------------------------------------------------


def execute_purge(
    session: Session,
    account: Account | None,
    batches: Sequence[datetime],
    *,
    unlink: bool,
    actor_token_id: uuid.UUID | None,
    include_corrections: bool = False,
    row_ids: Sequence[uuid.UUID] = (),
    previewed: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Purge the selection in ONE transaction (caller commits).

    Raises ``RepairRefused`` before writing anything when the plan refuses or
    no longer matches the ``previewed`` counts the operator saw, and after
    writing (the caller rolls back) when what ran differs from it."""
    holder: list[RetiredPlan] = []

    def make() -> removal.RemovalPlan:
        holder.clear()
        holder.append(plan_purge(session, account, batches, row_ids=row_ids))
        return holder[0].removal

    try:
        removal.lock_and_plan(session, make)
    except removal.RemovalRefused as exc:
        raise RepairRefused(str(exc)) from exc
    plan = holder[0]
    refusal = plan.refusal(unlink=unlink, include_corrections=include_corrections)
    if refusal is not None:
        raise RepairRefused(refusal)
    expected = plan.counts()
    if previewed is not None and previewed != expected:
        raise RepairRefused(
            f"the selection changed since the preview ({previewed} -> {expected}); run it again"
        )
    try:
        done = removal.execute_removal(session, plan.removal)
    except removal.RemovalRefused as exc:
        raise RepairRefused(str(exc)) from exc
    if (
        done["transactions_deleted"] != expected["transactions_deleted"]
        or done["rows_restored"] != expected["rows_restored"]
    ):
        raise RepairRefused(
            f"the purge deleted {done['transactions_deleted']} and restored "
            f"{done['rows_restored']}, not the planned {expected['transactions_deleted']} and "
            f"{expected['rows_restored']}; nothing was committed"
        )

    summary: dict[str, Any] = {
        "scope": plan.scope,
        "batches": [b.isoformat() for b in plan.batches],
        "rows": [str(r) for r in plan.row_ids],
        "include_corrections": include_corrections,
        **expected,
        "postings_deleted": done["postings_deleted"],
        "lineage_nulled": done["lineage_nulled"],
        "payees_deleted": done["payees_deleted"],
        "restored": done["restored"],
        "reverted": [str(v.transfer.id) for v in plan.removal.reverted],
        "person_corrected": [str(r) for r in plan.removal.person_corrected],
        "unbacked_transfers": [str(u.transfer_id) for u in plan.unbacked],
        "starting_balances": done["starting_balances"],
    }
    per_account = removal.account_rows(plan.removal)
    for account_id, effect in plan.removal.effects.items():
        facts = {
            **summary,
            "path": effect.account.path,
            "account_rows_deleted": len(per_account.get(account_id, [])),
            "balance_change": str(effect.change),
            "deleted_ids": per_account.get(account_id, []),
        }
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="account.purge_retired_rows",
            entity_type="account",
            entity_id=account_id,
            before=facts,
        )
        events.emit(
            session,
            type_="account.retired_rows_purged",
            entity_type="account",
            entity_id=account_id,
            payload={
                "path": effect.account.path,
                "batches": summary["batches"],
                "rows": summary["rows"],
                # Every selected row is deleted now (decision 171); the key
                # stays for subscribers of the decision-72 shape.
                "transactions_voided": 0,
                "transactions_deleted": len(per_account.get(account_id, [])),
                "transactions_restored": sum(
                    1 for r in plan.removal.restore if any(a == account_id for a, _ in r.row.legs)
                ),
                "balance_change": str(effect.change),
            },
        )
    session.flush()
    return summary


# --------------------------------------------------------------------------
# CLI orchestration (thin shell around the service functions above)
# --------------------------------------------------------------------------


def _status_text(counts: dict[str, int]) -> str:
    return ", ".join(f"{s}={n}" for s, n in sorted(counts.items()))


def _print_batches(account: Account | None, batches: list[Batch]) -> None:
    where = account.path if account is not None else "any account"
    if not batches:
        typer.echo(f"No import rows without a source fetch on {where}; nothing to purge.")
        return
    typer.echo(f"Account: {where}")
    typer.echo("Import rows with no source fetch, by creation batch (oldest first):")
    for b in batches:
        audit_hint = ", ".join(b.provenance) if b.provenance else "none retained"
        on = f"  on {', '.join(b.accounts)}" if b.accounts else ""
        typer.echo(
            f"  {b.created_at.isoformat()}  rows={b.rows} ({_status_text(b.status_counts)})"
            f"  dated {b.first_date.isoformat()}..{b.last_date.isoformat()}  audit: {audit_hint}"
            + on
        )
    typer.echo(
        "\nPreview one with --batch <created_at> (dry run), then add --apply to execute."
        " Manual QIF/CSV imports are batches too — check the audit column before naming one."
    )


def _row_line(row: Transaction, account_id: uuid.UUID | None) -> str:
    own = [p for p in row.postings if account_id is None or p.account_id == account_id]
    real = [p for p in own if not p.account.is_virtual] or own
    amount = sum((Decimal(p.amount) for p in real[:1]), Decimal("0"))
    where = ", ".join(
        p.account.path if p.account.is_virtual else f"[{p.account.path}]"
        for p in row.postings
        if p not in real[:1]
    )
    description = (row.description or "")[:40]
    return (
        f"    {row.date.isoformat()}  {row.status:<8} {removal.money(amount):>12}  "
        f"{where or '-'}  {description}"
    )


def print_effects(plan: removal.RemovalPlan) -> None:
    """Each account the removal touches: rows, balance change, starting
    balance, bank comparison and reconciliations after."""
    if not plan.effects:
        return
    typer.echo("  per account:")
    for effect in plan.effects.values():
        a = effect.account
        since = f" from {effect.earliest.isoformat()}" if effect.earliest else ""
        typer.echo(
            f"    {a.path}: {effect.rows} row(s); balance changes by "
            f"{removal.money(effect.change)}{since}"
        )
        sb = effect.starting_balance
        if sb is not None:
            moved = removal.money(sb.amount_after - sb.amount_before)
            typer.echo(
                f"      starting balance gives way: {removal.money(sb.amount_before)} -> "
                f"{removal.money(sb.amount_after)} ({moved}), dated {sb.date_after.isoformat()}; "
                f"balances from {sb.horizon.isoformat()} on change by "
                f"{removal.money(effect.change)}"
            )
        if a.mapped:
            verdict = (
                "unchanged"
                if effect.change == 0
                else f"moves by {removal.money(effect.change)} (until history replaces it)"
            )
            typer.echo(f"      bank comparison: {verdict}")
        for rec in effect.reconciliations:
            typer.echo(
                f"      reconciliation {rec.as_of.isoformat()} ({rec.basis}): difference "
                f"{removal.money(rec.difference_now)} -> {removal.money(rec.difference_after)}"
            )


def shown[T](items: Sequence[T], full: bool) -> tuple[Sequence[T], str]:
    """The items a list prints, and the note that says when it is not all of
    them (issue #891): every list is complete with ``--full``."""
    if full or len(items) <= SAMPLE_ROWS:
        return items, ""
    return items[:SAMPLE_ROWS], f"  (showing {SAMPLE_ROWS} of {len(items)}; --full lists every one)"


def _real_leg(row: removal.Row, accounts: dict[uuid.UUID, removal.AccountFacts]) -> str:
    leg = next(((a, amt) for a, amt in row.legs if not accounts[a].is_virtual), None)
    if leg is None:
        return "-  -"
    return f"{accounts[leg[0]].path}  {row.date.isoformat()}  {removal.money(leg[1])}"


def _absorbing_line(plan: removal.RemovalPlan, verdict: removal.AbsorbingTransfer) -> str:
    """One transfer that absorbed selected rows: the leg on the account the
    absorbed rows were on, with its date and amount, and its other side."""
    accounts = plan.accounts
    own = sorted(verdict.own, key=lambda a: accounts[a].path)
    legs = ", ".join(f"{accounts[a].path} {removal.money(verdict.leg(a))}" for a in own) or "-"
    others = ", ".join(
        sorted(
            accounts[a].path
            for a, _ in verdict.transfer.legs
            if a not in verdict.own and not accounts[a].is_virtual
        )
    )
    absorbed = ", ".join(str(r) for r in verdict.absorbed)
    return (
        f"    {legs}  {verdict.transfer.date.isoformat()}  transfer {verdict.transfer.id} "
        f"with {others or '-'} (absorbed row {absorbed})"
    )


_MADE_BY = {
    "merge": "merged by Purser from rows that come back",
    "conversion": "converted from the row that comes back as it was",
}


def print_links(
    session: Session, plan: removal.RemovalPlan, *, unlink: bool, full: bool = False
) -> None:
    flag = "  -> undone (--unlink)" if unlink else "  (refused without --unlink)"
    if plan.reverted:
        items, note = shown(plan.reverted, full)
        typer.echo(
            "  transfers that absorbed selected rows, reverted to the rows they were made "
            f"from (the leg goes, no other balance moves): {len(plan.reverted)}{flag}{note}"
        )
        for verdict in items:
            typer.echo(_absorbing_line(plan, verdict) + f"; {_MADE_BY[verdict.made_by]}")
    if plan.restore:
        items_r, note = shown(plan.restore, full)
        typer.echo(f"  outside rows restored on their own account: {len(plan.restore)}{flag}{note}")
        for item in items_r:
            batch = (
                f"; it belongs to batch {item.row.created_at.isoformat()} (name it with "
                "--all-accounts to remove it too)"
                if item.row.origin == RETIRED_ORIGIN and item.row.source_fetch_id is None
                else ""
            )
            how = "  as it was before its conversion" if item.in_place else ""
            typer.echo(
                f"    {_real_leg(item.row, plan.accounts)}  {item.status}  "
                f"(row {item.row.id}){how}{batch}"
            )
    if plan.kept_transfers:
        items_k, note = shown(plan.kept_transfers, full)
        typer.echo(
            "  transfers that absorbed selected rows and STAY: their leg stays without the row "
            f"behind it, as before the absorb: {len(plan.kept_transfers)}{note}"
        )
        for verdict in items_k:
            typer.echo(_absorbing_line(plan, verdict) + f"; {verdict.reason}")
    matches = len(plan.matches_release) + len(plan.matches_dropped)
    if matches or plan.matches_reject:
        typer.echo(
            f"  matches: {len(plan.matches_release)} confirmed released (the bill is expected "
            f"again), {len(plan.matches_dropped)} confirmed dropped (the outside row settles "
            f"nothing now), {len(plan.matches_reject)} proposal(s) rejected{flag}"
        )
    kept = Counter(kind for _row, _holder, kind in plan.kept_holders if kind != "absorbed")
    if kept:
        labels = {
            "split": "backing a split that stays (its line stays)",
            "feed": "taken over by a feed row that stays",
            "settled": "settling a bill that stays settled by its outside row",
        }
        for kind, count in sorted(kept.items()):
            typer.echo(f"  void rows {labels[kind]}: {count}; the void row goes, no balance moves")


def print_restored(
    plan: removal.RemovalPlan, restored: list[dict[str, str]], *, full: bool
) -> None:
    """The rows an apply restored, as the dry run named them, by their new id."""
    if not restored:
        return
    by_original = {str(item.row.id): item for item in plan.restore}
    items, note = shown(restored, full)
    typer.echo(f"Restored rows: {len(restored)}{note}")
    for entry in items:
        item = by_original.get(entry["original_id"])
        where = _real_leg(item.row, plan.accounts) if item is not None else "-"
        typer.echo(f"    {where}  {entry['status']}  row {entry['id']}")


def print_removal(
    session: Session,
    plan: removal.RemovalPlan,
    *,
    include_corrections: bool,
    unlink: bool,
    noun: str = "selected rows",
    full: bool = False,
) -> None:
    rows = plan.rows
    statuses = Counter(rows[i].status for i in plan.seeds)
    typer.echo(f"  {noun}: {len(plan.seeds)} ({_status_text(dict(statuses))})")
    typer.echo(f"  rows to hard-delete with everything derived from them: {len(rows)}")
    if plan.corrections:
        verb = "removed with them:" if include_corrections else "refused without"
        typer.echo(
            f"    corrections: {len(plan.corrections)} rows of {len(plan.corrected_roots)} "
            f"corrected rows ({verb} --include-corrections); "
            f"{len(plan.converted_to_transfer)} converted to a transfer"
        )
        if plan.person_corrected:
            people, note = shown(plan.person_corrected, full)
            typer.echo(
                f"    corrected by a person or an agent (that choice is lost): "
                f"{len(plan.person_corrected)}: {', '.join(str(i) for i in people)}{note}"
            )
    merged = plan.ids(removal.MERGED_TRANSFER)
    if merged:
        typer.echo(f"    transfers merged from selected rows: {len(merged)}")
    successors = plan.ids(removal.SUCCESSOR)
    if successors:
        typer.echo(f"    rows carrying a selected row on (clones, successors): {len(successors)}")
    if plan.import_equity:
        securities = sum(
            1
            for i in plan.import_equity
            if any(plan.accounts[a].path == ledger_service.SECURITIES_PATH for a, _ in rows[i].legs)
        )
        typer.echo(
            f"    the import's own entries on equity (opening balances, investment cash): "
            f"{len(plan.import_equity)}; they go with it"
        )
        if securities:
            typer.echo(
                "    the holdings an investment import recorded (share counts, splits, closes) "
                "stay: only ledger rows are removed"
            )
    print_links(session, plan, unlink=unlink, full=full)
    if plan.suggestions:
        typer.echo(
            f"  open inbox cards drawn only from these rows (deleted): {len(plan.suggestions)}"
        )
    print_effects(plan)
    if plan.blocked:
        for reason in plan.blocked:
            typer.echo(f"  REFUSED: {reason}")


def print_unbacked(unbacked: Sequence[UnbackedLeg], *, full: bool) -> None:
    """The transfers that stay with a leg on a purged account no row backs
    (#948), each with its account, date, amount and what to do."""
    if not unbacked:
        return
    items, note = shown(unbacked, full)
    typer.echo(
        "  transfers that STAY with a leg on a purged account that no row backs (made from "
        "the other side's row, or typed); each will meet the replacement import, and if the "
        f"new data carries that side the month counts it twice: {len(unbacked)}{note}"
    )
    for u in items:
        typer.echo(
            f"    {u.account}  {u.on.isoformat()}  {removal.money(u.amount)}  transfer "
            f"{u.transfer_id} with {u.other}; {u.remedy}"
        )


def _print_plan(
    session: Session,
    plan: RetiredPlan,
    *,
    unlink: bool,
    include_corrections: bool,
    full: bool = False,
) -> None:
    typer.echo(f"Account: {plan.scope}")
    if plan.batches:
        typer.echo(f"Batches: {', '.join(b.isoformat() for b in plan.batches)}")
    if plan.row_ids:
        named, note = shown(plan.row_ids, full)
        typer.echo(f"Rows: {len(plan.row_ids)}: {', '.join(str(r) for r in named)}{note}")
    for reason in plan.refused_rows:
        typer.echo(f"  REFUSED: {reason}")
    print_removal(
        session,
        plan.removal,
        include_corrections=include_corrections,
        unlink=unlink,
        full=full,
    )
    print_unbacked(plan.unbacked, full=full)
    seeds = sorted((plan.removal.rows[i] for i in plan.removal.seeds), key=lambda r: (r.date, r.id))
    if seeds:
        listed, note = shown(seeds, full)
        typer.echo(f"  selected rows: {len(seeds)}{note}")
        for start in range(0, len(listed), 1000):
            chunk = [r.id for r in listed[start : start + 1000]]
            loaded = session.execute(
                select(Transaction)
                .options(selectinload(Transaction.postings).selectinload(Posting.account))
                .where(Transaction.id.in_(chunk))
            ).scalars()
            for row in sorted(loaded, key=lambda t: (t.date, t.id)):
                typer.echo(_row_line(row, plan.account.id if plan.account else None))
    typer.echo("  rows outside the selection: UNTOUCHED except as listed above")
    typer.echo("  raw_fetches: UNTOUCHED (append-only archive stays whole)")


def run_purge_retired(
    ref: str | None,
    *,
    batch_values: list[str],
    row_values: list[str] | None = None,
    unlink: bool,
    execute: bool,
    include_corrections: bool = False,
    all_accounts: bool = False,
    full: bool = False,
) -> None:
    """Entry point for `purser admin purge-retired-rows`."""
    from purser.db import get_sessionmaker

    if (ref is None) == (not all_accounts):
        typer.echo("error: name an account, or pass --all-accounts (not both)", err=True)
        raise typer.Exit(2)
    with get_sessionmaker()() as session:
        try:
            account = resolve_account(session, ref) if ref is not None else None
            batches = [parse_batch(v) for v in batch_values]
            row_ids = [parse_row(v) for v in row_values or []]
        except ledger_service.LedgerError as exc:  # not found, or a malformed path (#214)
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        except RepairRefused as exc:
            typer.echo(f"refused: {exc}", err=True)
            raise typer.Exit(1) from exc

        if not batches and not row_ids:
            if execute:
                typer.echo(
                    "refused: name the batch(es) to purge with --batch or the rows with --row "
                    "(run without --apply to list the batches)",
                    err=True,
                )
                raise typer.Exit(1)
            _print_batches(account, list_batches(session, account))
            return

        plan = plan_purge(session, account, batches, row_ids=row_ids)
        _print_plan(
            session, plan, unlink=unlink, include_corrections=include_corrections, full=full
        )
        refusal = plan.refusal(unlink=unlink, include_corrections=include_corrections)
        if refusal is not None:
            typer.echo(f"\nrefused: {refusal}", err=True)
            raise typer.Exit(1)
        if not execute:
            typer.echo("\nDry run — nothing changed. Re-run with --apply to execute.")
            return

        typer.echo(f"\n{_PGDUMP_BANNER}")
        try:
            summary = execute_purge(
                session,
                account,
                batches,
                unlink=unlink,
                include_corrections=include_corrections,
                row_ids=row_ids,
                actor_token_id=None,
                previewed=plan.counts(),
            )
        except RepairRefused as exc:
            session.rollback()
            typer.echo(f"refused: {exc}", err=True)
            raise typer.Exit(1) from exc
        except DBAPIError as exc:
            reason = removal.lock_conflict(exc)
            if reason is None:
                raise
            session.rollback()
            typer.echo(f"refused: {reason}", err=True)
            raise typer.Exit(1) from exc
        session.commit()
        from purser import networth

        networth.consume_watermark()
        typer.echo(
            f"Purged {summary['transactions_deleted']} rows on {summary['accounts']} account(s) "
            f"({summary['correction_rows']} correction rows, {summary['merged_transfers']} "
            f"merged transfers, {summary['transfers_reverted']} transfers reverted to the rows "
            f"they were made from); restored {summary['rows_restored']} outside row(s); "
            f"{summary['matches_released'] + summary['matches_dropped']} match(es) released, "
            f"{summary['matches_rejected']} rejected."
        )
        print_restored(plan.removal, summary["restored"], full=full)
