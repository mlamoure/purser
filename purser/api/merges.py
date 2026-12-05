"""Merges API: a destination's bank rows settle split entries (issue #1042,
DESIGN §3.3, decision 185).

A merge settles one or several split entries (``[Account]`` lines of
splits) with the destination account's own bank rows of an equal total; the
rows become the record in that account's register, on the bank's dates, and
the money counts once. One row for one entry is usually settled by the
matcher itself; several entries for one row is always an explicit merge,
here or through the MCP tool ``merge_split_entries``. ``dry_run`` shows what
would happen. Unmerge is exact. Keep records entries the feed will never
send a row for.
"""

import uuid
from datetime import date as date_type
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from purser import ledger, merges
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import Emits, disclose
from purser.db import DbSession

router = APIRouter(prefix="/merges", tags=["merges"])


class EntryIn(BaseModel):
    """A split entry: the split (any row of its correction chain) and, when
    it has more than one line on the account, the line (1-based, the order
    `GET /transactions/{id}` lists `split.lines`)."""

    model_config = ConfigDict(extra="forbid")

    transaction_id: uuid.UUID
    line: int | None = Field(default=None, ge=1, le=50)


class MergeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[EntryIn] = Field(min_length=1, max_length=merges.MAX_ENTRIES)
    row_ids: list[uuid.UUID] = Field(
        min_length=1,
        max_length=merges.MAX_ROWS,
        description="the destination's bank rows: their total equals the entries' total",
    )
    account: str | None = Field(
        default=None, description="the destination account (path or id); default the rows'"
    )
    dry_run: bool = False


class KeepIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[EntryIn] = Field(min_length=1, max_length=merges.MAX_ENTRIES)
    dry_run: bool = False


class MergeEntryOut(BaseModel):
    transaction_id: uuid.UUID | None
    line: int
    date: date_type | None
    payee: str | None = None
    amount: Decimal = Field(description="the leg the line books on the account")
    memo: str | None = None


class MergeRowOut(BaseModel):
    transaction_id: uuid.UUID
    date: date_type
    amount: Decimal
    status: str
    description: str | None = None


class MergeOut(BaseModel):
    """A merge (or, with `dry_run`, what it would be): the account, the
    entries it settles, the rows that are its record and the record's date
    (the latest row's). `kind` is `feed_rows`, or `kept` for entries kept
    as they are."""

    merge_id: uuid.UUID | None = None
    dry_run: bool = False
    kind: str
    account: str | None
    account_id: uuid.UUID
    automatic: bool = False
    converted: bool = False
    date: date_type | None = None
    amount: Decimal
    entries: list[MergeEntryOut]
    rows: list[MergeRowOut] = Field(default_factory=list)
    created_at: datetime | None = None
    unmerged_at: datetime | None = None
    unmerged: bool = False


class WaitingEntryOut(MergeEntryOut):
    transaction_id: uuid.UUID  # a waiting entry's split is live
    waiting_days: int
    long_waiting: bool = Field(
        description=f"waiting longer than {merges.WAIT_ATTENTION_DAYS} days: Needs attention "
        "lists it, with Keep"
    )


class UndoneOut(BaseModel):
    merge_id: uuid.UUID
    at: datetime | None
    reason: str | None


class SplitEntriesOut(BaseModel):
    """One destination account's waiting split entries and the bank rows
    that could settle them, side by side and never paired (rule 4)."""

    account_id: uuid.UUID
    account: str
    account_name: str
    entries: list[WaitingEntryOut]
    rows: list[MergeRowOut]
    undone: list[UndoneOut] = Field(default_factory=list)
    oldest: date_type | None = None


def _handle(exc: ledger.LedgerError) -> HTTPException:
    code = 404 if isinstance(exc, ledger.NotFoundError) else 422
    return HTTPException(code, str(exc))


def _out(result: dict[str, Any]) -> MergeOut:
    return MergeOut(**{k: v for k, v in result.items() if k in MergeOut.model_fields})


_MERGE_EMITS = Emits(
    payee=True,
    description=("rows[].description",),
    amount=("amount", "entries[].amount", "rows[].amount"),
)


@router.post("")
def create_merge(body: MergeIn, token: WriteToken, session: DbSession) -> MergeOut:
    """Settle split entries with the destination's bank rows (decision 185):
    the rows become the record in the destination's register, on the
    bank's dates; the entries leave it and are listed on the record. The
    entries and the rows sum exactly the same. Several entries for one row
    (a paycheck and a bonus check paid the same day, one plan contribution)
    is always this explicit call; one entry for one row is usually settled
    by the matcher. `dry_run` checks everything and writes nothing."""
    try:
        result = merges.merge(
            session,
            entries=[merges.EntryRef(e.transaction_id, e.line) for e in body.entries],
            row_ids=list(body.row_ids),
            account_ref=body.account,
            token=token,
            dry_run=body.dry_run,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if body.dry_run:
        session.rollback()
    else:
        session.commit()
    return _out(result)


@router.post("/keep")
def keep_entries(body: KeepIn, token: WriteToken, session: DbSession) -> MergeOut:
    """Keep split entries as they are: the feed will not send their row (a
    plan that never reports the contribution). They stop waiting, so a
    brokerage's balance true-up corrects them and Needs attention stops
    listing them. No ledger change; `DELETE /merges/{id}` takes it back."""
    try:
        result = merges.keep(
            session,
            entries=[merges.EntryRef(e.transaction_id, e.line) for e in body.entries],
            token=token,
            dry_run=body.dry_run,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if body.dry_run:
        session.rollback()
    else:
        session.commit()
    return _out(result)


@router.get("/{merge_id}", dependencies=[disclose(_MERGE_EMITS)])
def get_merge(merge_id: uuid.UUID, token: ReadToken, session: DbSession) -> MergeOut:
    """One merge: its entries, its record rows and whether it stands."""
    try:
        record = merges.get_merge(session, merge_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return _out({**merges.describe(session, record), "merge_id": record.id})


@router.delete("/{merge_id}")
def unmerge(
    merge_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    dry_run: Annotated[bool, Query()] = False,
) -> MergeOut:
    """Undo a merge exactly: each row gets its category back and each split
    entry is back on the account, waiting again. A one-to-one match undone
    is remembered, so it is never settled automatically again. A kept
    record simply ends."""
    try:
        result = merges.unmerge(session, merge_id=merge_id, token=token, dry_run=dry_run)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if dry_run:
        session.rollback()
    else:
        session.commit()
    return _out({**result, "merge_id": merge_id})


@router.get(
    "",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=("[].rows[].description",),
                amount=("[].entries[].amount", "[].rows[].amount"),
            )
        )
    ],
)
def split_entries(
    token: ReadToken,
    session: DbSession,
    account: Annotated[
        str | None, Query(description="one destination account (path or id); default all")
    ] = None,
) -> list[SplitEntriesOut]:
    """Waiting split entries per destination account, with the bank rows
    that could settle them, side by side and never paired: what Needs
    attention lists, and what the Merge action in a register offers."""
    account_id = None
    if account:
        try:
            account_id = ledger.resolve_account(session, account).id
        except ledger.LedgerError as exc:
            raise _handle(exc) from exc
    return [
        SplitEntriesOut(**item)
        for item in merges.attention_items(session, account_id=account_id, everything=True)
    ]
