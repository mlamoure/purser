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

``GET /merges`` is the register's list: every waiting entry and the rows
that could settle them, the combinations the evidence supports (decision
227: what Needs attention lists) and, on each entry, ``no_counterpart``
(decision 228: historical, the account reconciliation's, with Keep).
"""

import uuid
from datetime import date as date_type
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from purser import ledger, merges, transaction_identity
from purser.admin import security
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import Emits, disclose
from purser.api.matching import (
    CONFIRM_LINKS_DOC,
    CREATE_RULE_DOC,
    LINK_EARLIER_DOC,
    LinkRuleOutcomeOut,
)
from purser.db import DbSession
from purser.decimals import PlainDecimal
from purser.live.topics import LEDGER, live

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
    create_rule: bool | None = Field(default=None, description=CREATE_RULE_DOC)
    link_earlier: bool | None = Field(default=None, description=LINK_EARLIER_DOC)
    confirm_links: int | None = Field(default=None, description=CONFIRM_LINKS_DOC)


class KeepIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[EntryIn] = Field(min_length=1, max_length=merges.MAX_ENTRIES)
    account: str | None = Field(
        default=None,
        description="the account whose lines are kept (path or id); needed when the entries' "
        "lines book to several accounts",
    )
    dry_run: bool = False


class MergeEntryOut(BaseModel):
    transaction_id: uuid.UUID | None
    line: int
    date: date_type | None
    payee: str | None = None
    amount: PlainDecimal = Field(description="the leg the line books on the account")
    memo: str | None = None


class MergeRowOut(BaseModel):
    transaction_id: uuid.UUID
    date: date_type
    amount: PlainDecimal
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
    amount: PlainDecimal
    entries: list[MergeEntryOut]
    rows: list[MergeRowOut] = Field(default_factory=list)
    created_at: datetime | None = None
    unmerged_at: datetime | None = None
    unmerged: bool = False
    link_rule: LinkRuleOutcomeOut | None = Field(
        default=None,
        description="a merge made by POST /merges: its transfer_link rule (create_rule) or "
        "whether the pattern repeats (decision 241)",
    )


class WaitingEntryOut(MergeEntryOut):
    transaction_id: uuid.UUID  # a waiting entry's split is live
    waiting_days: int = Field(description="days from the split's date to the ledger day")
    no_counterpart: bool = Field(
        description="historical with no plausible counterpart (decision 228): dated more than "
        f"{merges.ROW_WINDOW_AFTER_DAYS} days before the ledger day, and no unconfirmed bank "
        "row fits it, alone (its amount exactly, inside its row window) or in a combination. "
        "Listed in the account's reconciliation with Keep (POST /merges/keep), never in "
        "Needs attention"
    )


class CombinationEntryOut(MergeEntryOut):
    transaction_id: uuid.UUID
    days_from_row: int = Field(
        description="the split's date less the bank row's, in days (negative: dated before it)"
    )


class CombinationOut(BaseModel):
    """A merge the evidence supports (decision 227): one unconfirmed bank
    row and two or more waiting entries of the account, each dated so the
    row is inside its row window, summing exactly to the row. Never merged
    by Purser: `POST /merges` with these entries and this row merges it."""

    row: MergeRowOut
    entries: list[CombinationEntryOut] = Field(min_length=2)
    total: PlainDecimal = Field(description="the entries' sum")
    difference: PlainDecimal = Field(description="the row's amount less total: 0 for a combination")
    same_payee: bool = Field(description="every entry's split names the same payee")


class UndoneOut(BaseModel):
    merge_id: uuid.UUID
    at: datetime | None
    reason: str | None


class SplitEntriesOut(BaseModel):
    """One destination account's waiting split entries, the bank rows that
    could settle them (for a merge made by hand) and the combinations the
    evidence supports (decision 227)."""

    account_id: uuid.UUID
    account: str
    account_name: str
    entries: list[WaitingEntryOut] = Field(description="every waiting entry of the account")
    rows: list[MergeRowOut] = Field(
        description="the account's unconfirmed bank rows of the entries' sign (and every "
        f"combination's row), from {merges.ROW_WINDOW_BEFORE_DAYS} days before the oldest entry"
    )
    combinations: list[CombinationOut] = Field(
        default_factory=list,
        description="supported combinations, one at the most per bank row; Needs attention "
        "lists the account when there is one (or `undone` is not empty)",
    )
    undone: list[UndoneOut] = Field(
        default_factory=list,
        description="merges the bank's change of a pending row took back in the last week",
    )
    reconcile_count: int = Field(
        default=0,
        description="how many entries carry no_counterpart: the account reconciliation's list",
    )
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


def _merge_readback(token: WriteToken, *, dry_run: bool) -> bool:
    can_read = security.can_read(token.scopes)
    if dry_run and not can_read:
        raise HTTPException(403, "Previewing a merge requires read scope")
    return can_read


def _write_error(exc: ledger.LedgerError, can_read: bool) -> HTTPException:
    error = _handle(exc)
    return (
        error if can_read else HTTPException(error.status_code, "Could not apply the merge change")
    )


def _receipt(merge_id: uuid.UUID | str) -> Response:
    return Response(status_code=204, headers={"Location": f"/merges/{merge_id}"})


_MERGE_RECEIPT: dict[int | str, dict[str, Any]] = {
    204: {"description": "Merge change recorded by a write-only token."}
}


@router.post("", response_model=MergeOut, responses=_MERGE_RECEIPT)
def create_merge(body: MergeIn, token: WriteToken, session: DbSession) -> MergeOut | Response:
    """Settle split entries with the destination's bank rows (decision 185):
    the rows become the record in the destination's register, on the
    bank's dates; the entries leave it and are listed on the record. The
    entries and the rows sum exactly the same. Several entries for one row
    (a paycheck and a bonus check paid the same day, one plan contribution)
    is always this explicit call; one entry for one row is usually settled
    by the matcher. `dry_run` checks everything and writes nothing. With
    `create_rule` it also creates the transfer_link rule that settles entries
    like these on its own from now on (decision 241)."""
    from purser import link_rules

    can_read = _merge_readback(token, dry_run=body.dry_run)
    try:
        result, outcome = link_rules.merge(
            session,
            entries=[
                merges.EntryRef(transaction_identity.resolve(session, e.transaction_id), e.line)
                for e in body.entries
            ],
            row_ids=[transaction_identity.resolve(session, row) for row in body.row_ids],
            account_ref=body.account,
            token=token,
            dry_run=body.dry_run,
            create_rule=bool(body.create_rule),
            link_earlier=bool(body.link_earlier),
            confirm_links=body.confirm_links,
        )
    except ledger.LedgerError as exc:
        raise _write_error(exc, can_read) from exc
    if body.dry_run:
        session.rollback()
    else:
        session.commit()
    if not can_read:
        return _receipt(result["merge_id"])
    out = _out(result)
    if outcome is not None:
        out.link_rule = LinkRuleOutcomeOut(**outcome.fields(session))
    return out


@router.post("/keep", response_model=MergeOut, responses=_MERGE_RECEIPT)
def keep_entries(body: KeepIn, token: WriteToken, session: DbSession) -> MergeOut | Response:
    """Keep split entries as they are: the feed will not send their row (a
    plan that never reports the contribution, or history from before the
    feed). They stop waiting, so a brokerage's balance true-up corrects
    them and the account's reconciliation stops listing them. No ledger
    change; `DELETE /merges/{id}` takes it back. `account` names the account
    whose lines are kept when the entries' lines book to several."""
    can_read = _merge_readback(token, dry_run=body.dry_run)
    try:
        result = merges.keep(
            session,
            entries=[
                merges.EntryRef(transaction_identity.resolve(session, e.transaction_id), e.line)
                for e in body.entries
            ],
            token=token,
            dry_run=body.dry_run,
            account_ref=body.account,
        )
    except ledger.LedgerError as exc:
        raise _write_error(exc, can_read) from exc
    if body.dry_run:
        session.rollback()
    else:
        session.commit()
    if not can_read:
        return _receipt(result["merge_id"])
    return _out(result)


@router.get("/{merge_id}", dependencies=[disclose(_MERGE_EMITS)])
@live(LEDGER)
def get_merge(merge_id: uuid.UUID, token: ReadToken, session: DbSession) -> MergeOut:
    """One merge: its entries, its record rows and whether it stands."""
    try:
        record = merges.get_merge(session, merge_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return _out({**merges.describe(session, record), "merge_id": record.id})


@router.delete("/{merge_id}", response_model=MergeOut, responses=_MERGE_RECEIPT)
def unmerge(
    merge_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    dry_run: Annotated[bool, Query()] = False,
) -> MergeOut | Response:
    """Undo a merge exactly: each row gets its category back and each split
    entry is back on the account, waiting again. A one-to-one match undone
    is remembered, so it is never settled automatically again. A kept
    record simply ends."""
    can_read = _merge_readback(token, dry_run=dry_run)
    try:
        result = merges.unmerge(session, merge_id=merge_id, token=token, dry_run=dry_run)
    except ledger.LedgerError as exc:
        raise _write_error(exc, can_read) from exc
    if dry_run:
        session.rollback()
    else:
        session.commit()
    if not can_read:
        return _receipt(merge_id)
    return _out({**result, "merge_id": merge_id})


@router.get(
    "",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=(
                    "[].rows[].description",
                    "[].entries[].memo",
                    "[].combinations[].row.description",
                    "[].combinations[].entries[].memo",
                ),
                amount=(
                    "[].entries[].amount",
                    "[].rows[].amount",
                    "[].combinations[].row.amount",
                    "[].combinations[].entries[].amount",
                    "[].combinations[].total",
                    "[].combinations[].difference",
                ),
            )
        )
    ],
)
@live(LEDGER)
def split_entries(
    token: ReadToken,
    session: DbSession,
    account: Annotated[
        str | None, Query(description="one destination account (path or id); default all")
    ] = None,
) -> list[SplitEntriesOut]:
    """Every waiting split entry per destination account, with the bank rows
    that could settle them: what the Merge action in a register offers.
    `combinations` are the merges the evidence supports (one bank row, two
    or more entries inside its row window, the same total exactly): Needs
    attention lists an account only when it has one, or a merge the bank's
    change took back. An entry with `no_counterpart` is historical: the
    account's reconciliation lists it, with Keep."""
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
