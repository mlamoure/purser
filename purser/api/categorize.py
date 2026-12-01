"""AI/deterministic categorization API."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from purser import categorize as service
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, disclose
from purser.db import get_session
from purser.ledger import LedgerError

DbSession = Annotated[Session, Depends(get_session)]

router = APIRouter(prefix="/categorize", tags=["categorize"])


class CategorizeStatus(BaseModel):
    provider: str = Field(description="none (off) · local · openai · anthropic.")
    model: str = Field(description="The model in use; empty when none is chosen.")
    configured: bool = Field(description="A provider is chosen, so AI categorization is on.")
    daily_limit: int = Field(
        description="ai_daily_limit: the most transactions the automatic pass (after a sync, "
        "POST /categorize/run) sends to the provider in one ledger day. 0 sends none."
    )
    asked_today: int = Field(
        description="Transactions the automatic pass has sent this ledger day (the household "
        "time zone). Transactions asked about on request (POST /categorize/ask) are not counted."
    )
    remaining_today: int = Field(description="daily_limit less asked_today, never below 0.")
    waiting: int = Field(
        description="Uncategorized transactions the current provider and model have not been "
        "asked about: the most the automatic pass still has to send, newest first. A rule or "
        "an earlier choice for the payee may categorize some of them without the model."
    )
    unplaced: int = Field(
        description="Uncategorized transactions the current provider and model were asked "
        "about and did not place (no usable answer, or one below the confidence floor). They "
        "are not sent again until the provider or the model changes; categorize them yourself."
    )


@router.get("/status", dependencies=[disclose(NOTHING)])
def status(token: ReadToken, session: DbSession) -> CategorizeStatus:
    """Provider configuration (never the key) and where the automatic pass
    stands today: the daily limit, how many transactions it has sent, and how
    many uncategorized transactions are waiting or could not be placed (#776).
    The core works with AI off."""
    return CategorizeStatus(**service.status(session))


@router.post("/run")
def run(token: WriteToken, session: DbSession) -> dict[str, int]:
    """Categorize uncategorized transactions: rules and deterministic
    payee-memory first, the configured model only for misses. Pending rows
    are edited in place; posted rows become reversal+replacement corrections.
    Provenance lands in the audit log. The model is sent at most
    `ai_daily_limit` transactions per ledger day across every run, newest
    first, and never one it has already answered about; the answer counts
    `rule`, `deterministic`, `ai`, `unresolved` (still uncategorized) and
    `deferred` (left for a later day by the limit)."""
    stats = service.run(session, token=token)
    session.commit()
    return stats


AskOutcome = Literal[
    "changed", "unchanged", "below_confidence", "no_answer", "refused", "skipped", "not_asked"
]


class AskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transaction_ids: list[uuid.UUID] = Field(
        min_length=1,
        max_length=service.MAX_ASK_TRANSACTIONS,
        description="The transactions to ask the model about, with or without a category.",
    )
    dry_run: bool = Field(
        False,
        description="Ask and answer without writing anything: no category changes and no "
        "record of the ask. The provider is still sent each transaction.",
    )


class AskResult(BaseModel):
    transaction_id: str
    outcome: AskOutcome = Field(
        description="changed: the category was changed (would be, on a dry run) · unchanged: "
        "the model chose the category the transaction has · below_confidence: the answer was "
        "under the bar, nothing written · no_answer: the reply was unusable · refused: the "
        "transaction cannot take the answer (`reason`) · skipped: never sent (`reason`) · "
        "not_asked: the provider failed first."
    )
    category: str | None = Field(None, description="The category it has (when it kept it).")
    old_category: str | None = Field(None, description="changed: the category it had.")
    new_category: str | None = Field(
        None, description="changed: the category it has now; `[account.path]` is a transfer."
    )
    suggested_category: str | None = Field(
        None, description="below_confidence, refused: what the model answered."
    )
    confidence: float | None = Field(None, description="The model's confidence, 0 to 1.")
    threshold: float | None = Field(
        None, description="below_confidence: the confidence the answer needed."
    )
    reason: str | None = Field(None, description="refused, skipped, not_asked: why.")
    current_id: uuid.UUID | None = Field(
        None,
        description="changed: the transaction that carries the category now. A posted "
        "transaction is never edited, so this is its replacement; a pending one keeps its id.",
    )


class AskOut(BaseModel):
    provider: str
    model: str
    dry_run: bool
    asked: int = Field(description="Transactions the provider answered about in this call.")
    counts: dict[str, int] = Field(description="How many transactions had each outcome.")
    provider_error: str | None = Field(
        None,
        description="Set when the provider failed and the call stopped asking: a status code "
        "or an error type, never the key or the provider's reply.",
    )
    results: list[AskResult] = Field(description="One per transaction, in the order given.")


@router.post("/ask", response_model_exclude_none=True)
def ask(body: AskIn, token: WriteToken, session: DbSession) -> AskOut:
    """Ask the AI provider to categorize the transactions you choose, with or
    without a category (#776). The model is asked directly, one request per
    transaction: rules and payee memory are not consulted. An answer is
    applied under the same bars as the automatic pass (`ai_min_confidence`;
    at least 0.85 for an `[account]` answer) and the same way (a pending
    transaction is edited in place, a posted one gets a reversal and a
    replacement), with `requested` in its audit provenance. `ai_daily_limit`
    does not apply. 422 when no provider is configured. A provider failure
    ends the asking: transactions already handled keep their outcome, the
    rest answer `not_asked`."""
    try:
        result = service.ask(
            session,
            transaction_ids=body.transaction_ids,
            dry_run=body.dry_run,
            token=token,
        )
    except LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    if body.dry_run:
        session.rollback()
    else:
        session.commit()
    return AskOut(**result)
