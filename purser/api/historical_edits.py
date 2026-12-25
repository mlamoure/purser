"""Preview, apply and undo a correction of posted transactions."""

import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from purser import historical_edits as edits
from purser import ledger
from purser.admin import security
from purser.admin.auth import WriteToken
from purser.db import DbSession
from purser.decimals import PlainDecimal
from purser.historical_edits import HistoricalEditIn

router = APIRouter(prefix="/transactions", tags=["transactions"])


class HistoricalEditApplyIn(HistoricalEditIn):
    preview_token: str = Field(min_length=64, max_length=64)
    retry_key: uuid.UUID
    remove_matches: bool = False


class EditPostingOut(BaseModel):
    account: str
    amount: PlainDecimal
    currency: str
    memo: str | None = None


class EditEntryOut(BaseModel):
    transaction_id: uuid.UUID
    date: date
    description: str | None
    payee: str | None
    postings: list[EditPostingOut]


class EditRemovalOut(BaseModel):
    id: uuid.UUID
    kind: str
    transaction_ids: list[uuid.UUID]


class HistoricalEditPreview(BaseModel):
    preview_token: str
    affected: list[EditEntryOut] = Field(
        description="Every entry the edit reads and protects against a concurrent change, "
        "including other entries that share a match with the edited one. It is not the "
        "list of what changes: `deltas` holds the account balance changes and "
        "`remove_matches` the matches the edit removes."
    )
    remove_matches: list[EditRemovalOut]
    deltas: list[EditPostingOut]


class HistoricalEditResult(BaseModel):
    transaction_id: uuid.UUID
    edit_id: uuid.UUID


def _error(exc: ledger.LedgerError) -> HTTPException:
    code = (
        409
        if isinstance(exc, edits.StaleEdit)
        else 404
        if isinstance(exc, ledger.NotFoundError)
        else 422
    )
    return HTTPException(code, str(exc))


@router.post("/{tx_id}/edit-preview", response_model=HistoricalEditPreview)
def preview_historical_edit(
    tx_id: uuid.UUID, body: HistoricalEditIn, token: WriteToken, session: DbSession
) -> Any:
    """Review posted source entries, required match removals and account deltas (read and write)."""
    if not security.can_read(token.scopes):
        raise HTTPException(403, "Previewing a posted edit requires read scope")
    try:
        return edits.preview(session, tx_id, body, token)
    except ledger.LedgerError as exc:
        raise _error(exc) from exc


@router.post("/{tx_id}/edit-apply", response_model=HistoricalEditResult)
def apply_historical_edit(
    tx_id: uuid.UUID, body: HistoricalEditApplyIn, token: WriteToken, session: DbSession
) -> Any:
    """Apply the reviewed edit atomically. Reusing the retry key returns the original receipt."""
    request = HistoricalEditIn.model_validate(
        body.model_dump(
            exclude={"preview_token", "retry_key", "remove_matches"}, exclude_unset=True
        )
    )
    try:
        result = edits.apply(
            session,
            tx_id,
            request,
            token,
            approved=body.preview_token,
            retry=body.retry_key,
            remove_matches=body.remove_matches,
        )
        session.commit()
        return result
    except ledger.LedgerError as exc:
        raise _error(exc) from exc


@router.post("/edits/{edit_id}/undo", response_model=HistoricalEditResult)
def undo_historical_edit(edit_id: uuid.UUID, token: WriteToken, session: DbSession) -> Any:
    """Restore the edit's source entries and matches with attributed corrections."""
    try:
        result = edits.undo(session, edit_id, token)
        session.commit()
        return result
    except ledger.LedgerError as exc:
        raise _error(exc) from exc
