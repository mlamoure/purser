"""Withdraw a reconciliation: its adjustment and its record (issue #847,
DESIGN §3.7, decision 171).

A reconciliation is a person's statement "the balance on D was X", and the
adjustment it posted made the ledger agree (§3.7). When better history
arrives for the dates before D, that adjustment plugs a gap the history now
fills, and the money is counted twice: the reconcile path cannot take it out
(the same date answers ``reconciliation_moved``, an earlier one is out of
order) and the adjustment, a posted row, has no void path (§4).

``purser admin withdraw-reconciliation <account> --as-of D`` removes the
claim and its adjustment WITH ITS WHOLE LINEAGE (a recategorization, a split
or a conversion to a transfer that explained it) through the shared removal
engine (``purser.admin.removal``): hard-deleted like the other guarded
purges, audited ``account.reconciliation_withdraw``, evented
``account.reconciliation_withdrawn``. The account's marker
(``reconciled_through``) moves back to the latest claim that remains, or to
none, and its starting balance gives way if the adjustment predates it.

Refused, unless asked explicitly:

- while LATER reconciliations of the account exist: each was computed on a
  ledger that held this adjustment, so removing it moves the balance they
  check. ``--include-later`` withdraws them too (newest first, each with its
  adjustment); ``--keep-later`` leaves them, and the dry run shows the
  difference each will then read;
- while a person accepted the adjustment or explained it (recategorized,
  split or converted it): ``--include-reviewed`` withdraws it anyway, and
  that review is lost with it.

Dry run by default; the apply run recomputes the plan under the account
lock and refuses when it no longer equals the preview.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date as date_type
from typing import Any, Literal

import typer
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from purser import audit, events, reconciliation
from purser import ledger as ledger_service
from purser.admin import removal
from purser.admin.feed_repair import RepairRefused
from purser.admin.retired_rows import print_removal
from purser.models import Account, AccountReconciliation

Later = Literal["refuse", "include", "keep"]

_PGDUMP_BANNER = (
    "⚠  This hard-deletes the adjustment and the claim and is IRREVERSIBLE. Run `pg_dump` first.\n"
)


def resolve_account(session: Session, ref: str) -> Account:
    account = ledger_service.resolve_account(session, ref)  # LedgerError -> caller
    if account.is_virtual:
        raise RepairRefused(f"{account.path} is a category; categories never reconcile")
    if account.closed_at is not None:
        raise RepairRefused(f"{account.path} is closed; reopen it before withdrawing")
    return account


@dataclass
class WithdrawPlan:
    account: Account
    as_of: date_type
    later_mode: Later
    target: AccountReconciliation | None
    later: list[AccountReconciliation]
    withdrawn: list[AccountReconciliation]
    removal: removal.RemovalPlan
    reviewed: list[str] = field(default_factory=list)  # why each reviewed one is
    marker_after: date_type | None = None

    def counts(self) -> dict[str, int]:
        return {"reconciliations_withdrawn": len(self.withdrawn), **self.removal.counts()}

    def refusal(self, *, include_reviewed: bool, unlink: bool) -> str | None:
        if self.target is None:
            return f"{self.account.path} has no reconciliation on {self.as_of.isoformat()}"
        if self.later and self.later_mode == "refuse":
            dates = ", ".join(r.as_of.isoformat() for r in self.later)
            return (
                f"{len(self.later)} later reconciliation(s) of {self.account.path} ({dates}) "
                "were computed on a ledger that holds this adjustment; pass --include-later to "
                "withdraw them too, or --keep-later to leave them (they then read out of "
                "balance by the differences shown)"
            )
        if self.reviewed and not include_reviewed:
            return (
                "; ".join(self.reviewed)
                + "; pass --include-reviewed to withdraw it anyway (that review is lost)"
            )
        # The adjustment's corrections are its explanations: they go with it
        # (the review check above is the person's say).
        return self.removal.refusal(include_corrections=True, unlink=unlink)


def plan_withdraw(
    session: Session, account: Account, as_of: date_type, *, later: Later = "refuse"
) -> WithdrawPlan:
    claims = list(
        session.execute(
            select(AccountReconciliation)
            .where(AccountReconciliation.account_id == account.id)
            .order_by(AccountReconciliation.as_of)
        ).scalars()
    )
    target = next((c for c in claims if c.as_of == as_of), None)
    after = [c for c in claims if c.as_of > as_of] if target is not None else []
    withdrawn = ([target] if target is not None else []) + (after if later == "include" else [])
    seeds = {c.adjustment_tx_id for c in withdrawn if c.adjustment_tx_id is not None}
    revaluation = session.execute(
        select(Account.id).where(Account.path == ledger_service.REVALUATION_PATH)
    ).scalar_one_or_none()
    plan = WithdrawPlan(
        account=account,
        as_of=as_of,
        later_mode=later,
        target=target,
        later=after,
        withdrawn=withdrawn,
        removal=removal.plan_removal(
            session,
            seeds,
            allowed_reconciliations={c.id for c in withdrawn},
            allowed_equity={revaluation} if revaluation is not None else set(),
        ),
    )
    gone = {c.id for c in withdrawn}
    remaining = [c.as_of for c in claims if c.id not in gone]
    plan.marker_after = max(remaining) if remaining else None
    people = set(plan.removal.person_corrected)
    for claim in withdrawn:
        if claim.adjustment_accepted_at is not None:
            plan.reviewed.append(
                f"the adjustment of {claim.as_of.isoformat()} was accepted on "
                f"{claim.adjustment_accepted_at.date().isoformat()}"
            )
        elif claim.adjustment_tx_id in people:
            plan.reviewed.append(
                f"the adjustment of {claim.as_of.isoformat()} was explained by a person or an "
                "agent (recategorized, split or converted)"
            )
    return plan


def execute_withdraw(
    session: Session,
    account: Account,
    as_of: date_type,
    *,
    later: Later,
    include_reviewed: bool,
    unlink: bool,
    actor_token_id: uuid.UUID | None,
    previewed: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Withdraw in ONE transaction (caller commits)."""
    holder: list[WithdrawPlan] = []

    def make() -> removal.RemovalPlan:
        holder.clear()
        holder.append(plan_withdraw(session, account, as_of, later=later))
        return holder[0].removal

    # The account itself is locked even when no adjustment row exists (a
    # zero-difference claim): its marker moves.
    from purser import locks

    locks.lock_account(session, account.id)
    try:
        removal.lock_and_plan(session, make)
    except removal.RemovalRefused as exc:
        raise RepairRefused(str(exc)) from exc
    plan = holder[0]
    refusal = plan.refusal(include_reviewed=include_reviewed, unlink=unlink)
    if refusal is not None:
        raise RepairRefused(refusal)
    expected = plan.counts()
    if previewed is not None and previewed != expected:
        raise RepairRefused(
            f"the reconciliation changed since the preview ({previewed} -> {expected}); "
            "run it again"
        )
    checks = reconciliation.check(session, plan.withdrawn)
    facts = [
        {
            "reconciliation_id": str(c.id),
            "as_of": c.as_of.isoformat(),
            "basis": c.basis,
            "target_balance": str(c.target_balance),
            "adjustment": str(c.adjustment),
            "adjustment_tx_id": str(c.adjustment_tx_id) if c.adjustment_tx_id else None,
            "adjustment_accepted_at": (
                c.adjustment_accepted_at.isoformat() if c.adjustment_accepted_at else None
            ),
            "difference": str(checks[c.id].difference),
        }
        for c in sorted(plan.withdrawn, key=lambda c: c.as_of, reverse=True)
    ]
    ids = [c.id for c in plan.withdrawn]

    def drop_claims() -> None:
        # The claim names its adjustment by foreign key: it goes first.
        session.execute(delete(AccountReconciliation).where(AccountReconciliation.id.in_(ids)))

    previous_marker = account.reconciled_through
    try:
        done = removal.execute_removal(session, plan.removal, before_delete=drop_claims)
    except removal.RemovalRefused as exc:
        raise RepairRefused(str(exc)) from exc
    if done["transactions_deleted"] != expected["transactions_deleted"]:
        raise RepairRefused(
            f"the withdrawal deleted {done['transactions_deleted']} rows, not the planned "
            f"{expected['transactions_deleted']}; nothing was committed"
        )
    account.reconciled_through = plan.marker_after
    session.flush()
    summary: dict[str, Any] = {
        "path": account.path,
        "withdrawn": facts,
        "later": plan.later_mode,
        "kept_later": [c.as_of.isoformat() for c in plan.later] if later == "keep" else [],
        "reconciled_through": plan.marker_after.isoformat() if plan.marker_after else None,
        **expected,
        "postings_deleted": done["postings_deleted"],
        "restored": done["restored"],
        "deleted_ids": sorted(str(i) for i in plan.removal.rows),
        "starting_balances": done["starting_balances"],
        "balance_changes": {e.account.path: str(e.change) for e in plan.removal.effects.values()},
    }
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="account.reconciliation_withdraw",
        entity_type="account",
        entity_id=account.id,
        before={
            "reconciled_through": previous_marker.isoformat() if previous_marker else None,
            "withdrawn": facts,
        },
        after=summary,
    )
    for fact in facts:
        events.emit(
            session,
            type_="account.reconciliation_withdrawn",
            entity_type="account",
            entity_id=account.id,
            payload={
                "path": account.path,
                "currency": account.currency.strip(),
                **{k: v for k, v in fact.items() if k != "difference"},
                "reconciled_through": summary["reconciled_through"],
            },
        )
    session.flush()
    return summary


# --------------------------------------------------------------------------
# CLI orchestration
# --------------------------------------------------------------------------


def _print_claims(session: Session, account: Account) -> None:
    checks = reconciliation.history(session, account.id, limit=1000)
    if not checks:
        typer.echo(f"{account.path} has no reconciliations; nothing to withdraw.")
        return
    typer.echo(f"Account: {account.path}  (reconciled through {account.reconciled_through})")
    typer.echo("Reconciliations, newest first:")
    for c in checks:
        r = c.reconciliation
        accepted = (
            f"accepted {r.adjustment_accepted_at.date().isoformat()}"
            if r.adjustment_accepted_at
            else "not accepted"
        )
        typer.echo(
            f"  {r.as_of.isoformat()}  {r.basis:<17} statement {removal.money(c.statement_balance)}"
            f"  adjustment {removal.money(r.adjustment)} ({accepted})"
            f"  {'in balance' if c.in_balance else 'off by ' + removal.money(c.difference)}"
        )
    typer.echo("\nPreview one with --as-of <date> (dry run), then add --apply to execute.")


def run_withdraw(
    ref: str,
    *,
    as_of: date_type | None,
    later: Later,
    include_reviewed: bool,
    unlink: bool,
    execute: bool,
    full: bool = False,
) -> None:
    """Entry point for `purser admin withdraw-reconciliation`."""
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        try:
            account = resolve_account(session, ref)
        except ledger_service.LedgerError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        except RepairRefused as exc:
            typer.echo(f"refused: {exc}", err=True)
            raise typer.Exit(1) from exc
        if as_of is None:
            if execute:
                typer.echo("refused: name the reconciliation with --as-of", err=True)
                raise typer.Exit(1)
            _print_claims(session, account)
            return

        plan = plan_withdraw(session, account, as_of, later=later)
        typer.echo(f"Account: {account.path}")
        for claim in sorted(plan.withdrawn, key=lambda c: c.as_of, reverse=True):
            typer.echo(
                f"  withdraw the reconciliation of {claim.as_of.isoformat()} ({claim.basis}): "
                f"target {removal.money(claim.target_balance)}, adjustment "
                f"{removal.money(claim.adjustment)}"
                + (" (accepted)" if claim.adjustment_accepted_at else "")
            )
        if plan.later and later != "include":
            verb = "kept (--keep-later)" if later == "keep" else "refused without a choice"
            typer.echo(
                f"  later reconciliations: {', '.join(c.as_of.isoformat() for c in plan.later)} "
                f"({verb})"
            )
        typer.echo(f"  reconciled through: {account.reconciled_through} -> {plan.marker_after}")
        print_removal(
            session,
            plan.removal,
            include_corrections=True,
            unlink=unlink,
            noun="adjustments",
            full=full,
        )
        refusal = plan.refusal(include_reviewed=include_reviewed, unlink=unlink)
        if refusal is not None:
            typer.echo(f"\nrefused: {refusal}", err=True)
            raise typer.Exit(1)
        if not execute:
            typer.echo("\nDry run — nothing changed. Re-run with --apply to execute.")
            return
        typer.echo(f"\n{_PGDUMP_BANNER}")
        try:
            summary = execute_withdraw(
                session,
                account,
                as_of,
                later=later,
                include_reviewed=include_reviewed,
                unlink=unlink,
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
            f"Withdrew {summary['reconciliations_withdrawn']} reconciliation(s) on "
            f"{summary['path']} ({summary['transactions_deleted']} adjustment rows deleted); "
            f"reconciled through {summary['reconciled_through']}."
        )
