"""Re-derive feed snapshots' cost basis from the archive (issue #1325,
decision 339).

``purser admin rederive-feed-basis`` reads each feed ``holdings_snapshots``
row's own archived fetch (``raw_fetch_id``), finds the account and the
symbol in it, and computes the basis again through ``importer.feed_holding``
with the account's ``feed_cost_basis`` setting: the same function the
import uses, so a repaired row is exactly what a sync would store today.
Only ``cost_basis`` changes; quantities and values stay as recorded.

A row whose fetch no longer names its account (the account's feed was
replaced or removed), or whose holding there has another quantity or value
than the row (the account was mapped onto another feed account that lists
the same symbol), keeps its basis and is counted as ``unread``. Closed
accounts are left out (named, refused), like the other feed repairs. Dry
run by default; ``--yes`` writes in one transaction, with one
``account.rederive_feed_basis`` audit row per account whose rows changed.
Re-running changes nothing. ``raw_fetches`` is only read.
"""

import uuid
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import typer
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from purser import audit
from purser import ledger as ledger_service
from purser.core import ledger as core
from purser.feed import envelope, providers
from purser.feed.importer import feed_holding, holding_symbol
from purser.feed.trueup import QUANTITY_PLACES, VALUE_PLACES, same
from purser.models import Account, HoldingsSnapshot, RawFetch


class RederiveRefused(Exception):
    """The account named cannot be repaired (-> exit 1)."""


def _stored(value: Decimal | None) -> Decimal | None:
    """A basis as the NUMERIC(20,4) column holds it."""
    return None if value is None else Decimal(value).quantize(core.QUANT, ROUND_HALF_UP)


def _accounts(session: Session, account_ref: str | None) -> dict[uuid.UUID, Account]:
    if account_ref is None:
        rows = session.execute(
            select(Account)
            .where(Account.type == "brokerage", Account.closed_at.is_(None))
            .order_by(Account.path)
        ).scalars()
        return {a.id: a for a in rows}
    account = ledger_service.resolve_account(session, account_ref)
    if account.type != "brokerage":
        raise RederiveRefused(
            f"{account.path} is a {account.type} account; only brokerage accounts hold feed "
            "holdings"
        )
    if account.closed_at is not None:
        raise RederiveRefused(f"{account.path} is closed; reopen it before re-deriving its basis")
    return {account.id: account}


def rederive(
    session: Session,
    *,
    account_ref: str | None,
    execute: bool,
    actor_token_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Count (and with ``execute`` write) the feed rows whose basis the
    archive now gives differently. Raises ``ledger.LedgerError`` for an
    account that does not exist and ``RederiveRefused`` for one that is not
    brokerage. The caller commits."""
    accounts = _accounts(session, account_ref)
    rows = session.execute(
        select(
            HoldingsSnapshot.id,
            HoldingsSnapshot.account_id,
            HoldingsSnapshot.symbol,
            HoldingsSnapshot.cost_basis,
            HoldingsSnapshot.quantity,
            HoldingsSnapshot.market_value,
            HoldingsSnapshot.raw_fetch_id,
        )
        .where(
            HoldingsSnapshot.source == "feed",
            HoldingsSnapshot.account_id.in_(list(accounts)),
        )
        .order_by(HoldingsSnapshot.raw_fetch_id, HoldingsSnapshot.id)
    ).all()
    counts: dict[uuid.UUID, dict[str, int]] = defaultdict(
        lambda: {"rows": 0, "changed": 0, "unread": 0}
    )
    changes: list[dict[str, Any]] = []
    fetch_id: uuid.UUID | None = None
    holdings: dict[str, list[dict[str, Any]]] = {}  # external id -> the fetch's holdings
    connection_id: uuid.UUID | None = None
    for row in rows:
        account = accounts[row.account_id]
        count = counts[account.id]
        count["rows"] += 1
        if row.raw_fetch_id is None:
            count["unread"] += 1
            continue
        if row.raw_fetch_id != fetch_id:
            # Rows come in fetch order: each fetch is decrypted once.
            fetch_id = row.raw_fetch_id
            raw = session.get(RawFetch, fetch_id)
            holdings, connection_id = {}, None
            if raw is not None:
                try:
                    payload = envelope.load(raw)
                except providers.UnknownProvider:
                    payload = {}
                ambiguous = envelope.duplicate_account_ids(payload)
                holdings = {
                    a["id"]: a.get("holdings") or []
                    for a in payload.get("accounts", [])
                    if a["id"] not in ambiguous
                }
                connection_id = raw.connection_id
        reported = (
            holdings.get(account.external_id)
            if account.external_id is not None and connection_id == account.connection_id
            else None
        )
        # The importer stores the first holding of a symbol (decision 88).
        holding = next((h for h in reported or [] if holding_symbol(h) == row.symbol), None)
        parsed = (
            feed_holding(holding, cost_basis_is=account.feed_cost_basis)
            if holding is not None
            else None
        )
        if (
            parsed is None
            or not same(row.quantity, parsed.quantity, QUANTITY_PLACES)
            or not same(row.market_value, parsed.market_value, VALUE_PLACES)
        ):
            # Not this row's holding: the account was mapped onto another
            # feed account since, which may list the same symbol.
            count["unread"] += 1
            continue
        basis = _stored(parsed.cost_basis)
        if basis != _stored(row.cost_basis):
            count["changed"] += 1
            changes.append({"id": row.id, "cost_basis": basis})
    if execute and changes:
        session.execute(update(HoldingsSnapshot), changes)
        for account_id, count in counts.items():
            if count["changed"]:
                audit.record(
                    session,
                    actor_token_id=actor_token_id,
                    action="account.rederive_feed_basis",
                    entity_type="account",
                    entity_id=account_id,
                    after={"feed_cost_basis": accounts[account_id].feed_cost_basis, **count},
                )
        session.flush()
    return {
        "accounts": [
            {"path": accounts[account_id].path, **count} for account_id, count in counts.items()
        ],
        "rows": sum(c["rows"] for c in counts.values()),
        "changed": len(changes),
        "unread": sum(c["unread"] for c in counts.values()),
        "executed": execute,
    }


def run(account_ref: str | None, *, execute: bool) -> None:
    """Entry point for `purser admin rederive-feed-basis`."""
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        try:
            result = rederive(session, account_ref=account_ref, execute=execute)
        except ledger_service.LedgerError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        except RederiveRefused as exc:
            typer.echo(f"refused: {exc}", err=True)
            raise typer.Exit(1) from exc
        for line in result["accounts"]:
            typer.echo(
                f"{line['path']}: {line['rows']} feed rows, {line['changed']} to change"
                + (
                    f", {line['unread']} whose fetch no longer names the account"
                    if line["unread"]
                    else ""
                )
            )
        typer.echo("raw_fetches: UNTOUCHED (read only)")
        if not execute:
            session.rollback()
            typer.echo("\nDry run — nothing changed. Re-run with --yes to execute.")
            return
        session.commit()
        typer.echo(f"Changed {result['changed']} of {result['rows']} feed rows.")
