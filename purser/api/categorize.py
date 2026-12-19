"""AI/deterministic categorization API."""

import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from purser import categorize as service
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, disclose
from purser.db import DbSession
from purser.ledger import LedgerError
from purser.live.topics import CLOCK, LEDGER, SETTINGS, live

router = APIRouter(prefix="/categorize", tags=["categorize"])


class CategorizeStatus(BaseModel):
    provider: str = Field(description="none (off) · local · openai · anthropic.")
    model: str = Field(description="The model in use; empty when none is chosen.")
    configured: bool = Field(description="A provider is chosen, so AI categorization is on.")
    daily_limit: int = Field(
        description="ai_daily_limit: the most transactions the automatic pass (after a sync, "
        "POST /categorize/run) and asks by an API token (POST /categorize/ask with a token, "
        "MCP recategorize_with_ai) together send to the provider in one ledger day. 0 sends "
        "none."
    )
    asked_today: int = Field(
        description="Transactions the automatic pass and asks by an API token, dry runs "
        "included, have sent this ledger day (the household time zone). Asks by a person "
        "signed in to the web app are not counted."
    )
    remaining_today: int = Field(description="daily_limit less asked_today, never below 0.")
    waiting: int = Field(
        description="Uncategorized transactions the current provider and model have not been "
        "asked about: the most the automatic pass still has to send, newest first. A rule or "
        "an earlier choice for the payee may categorize some of them without the model."
    )
    unplaced: int = Field(
        description="Uncategorized transactions the current provider and model were asked "
        "about and left uncategorized, including rows the model identified as transfers. They "
        "are not sent again until the provider or the model changes; categorize them yourself."
    )


@router.get("/status", dependencies=[disclose(NOTHING)])
@live(LEDGER, SETTINGS, CLOCK)
def status(token: ReadToken, session: DbSession) -> CategorizeStatus:
    """Provider configuration (never the key) and where the automatic pass
    stands today: the daily limit, how many transactions it has sent, and how
    many uncategorized transactions are waiting or could not be placed (#776).
    The core works with AI off."""
    return CategorizeStatus(**service.status(session))


@router.post("/run")
def run(token: WriteToken, session: DbSession) -> dict[str, int]:
    """Categorize uncategorized transactions: rules and deterministic
    payee-memory first, the configured model only for misses. Bank rows held
    for a scheduled transfer are skipped. The model can answer transfer,
    leaving the row uncategorized for Purser's transfer matching. Pending rows
    are edited in place; posted rows become reversal+replacement corrections.
    Provenance lands in the audit log. The model is sent at most
    `ai_daily_limit` transactions per ledger day across every run, newest
    first, and never one it has already answered about; the answer counts
    `rule`, `deterministic`, `ai`, `unresolved` (still uncategorized) and
    `deferred` (left for a later day by the limit). On a copy started inert
    (PURSER_INERT, decision 200) the model step is skipped, as with no
    provider: rules and payee memory run for every row, and the rows only
    the model could answer count `unresolved`."""
    stats = service.run(session, token=token)
    session.commit()
    return stats


AskOutcome = Literal[
    "changed",
    "unchanged",
    "transfer",
    "below_confidence",
    "no_answer",
    "refused",
    "skipped",
    "not_asked",
]


class AskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transaction_ids: list[uuid.UUID] = Field(
        min_length=1,
        max_length=service.MAX_ASK_TRANSACTIONS,
        description="The transactions to ask the model about, with or without a category. Rows "
        "held for a scheduled transfer are skipped.",
    )
    dry_run: bool = Field(
        False,
        description="Ask and answer without changing any category. The provider is still "
        "sent each transaction, so each one sent is recorded (marked a dry run) and, when an "
        "API token asks, counted toward the daily limit.",
    )


class AskResult(BaseModel):
    transaction_id: str
    outcome: AskOutcome = Field(
        description="changed: the category was changed (would be, on a dry run) · unchanged: "
        "the model chose the category the transaction has · transfer: the model identified a "
        "transfer and the category stayed as it was · below_confidence: the answer was "
        "under the bar, nothing written · no_answer: the reply was unusable · refused: the "
        "transaction cannot take the answer (`reason`) · skipped: never sent (`reason`) · "
        "not_asked: never sent, because the provider failed first or today's limit was "
        "reached (`reason`)."
    )
    category: str | None = Field(None, description="The category it has (when it kept it).")
    old_category: str | None = Field(None, description="changed: the category it had.")
    new_category: str | None = Field(None, description="changed: the category it has now.")
    suggested_category: str | None = Field(
        None, description="below_confidence, refused, transfer: what the model answered."
    )
    confidence: float | None = Field(None, description="The model's confidence, 0 to 1.")
    threshold: float | None = Field(
        None, description="below_confidence: the confidence the answer needed."
    )
    reason: str | None = Field(None, description="refused, skipped, not_asked: why.")
    current_id: uuid.UUID | None = Field(
        None,
        description="changed: the stable ID of the transaction with the updated category.",
    )


class AskLimit(BaseModel):
    daily_limit: int = Field(description="ai_daily_limit.")
    remaining_today: int = Field(
        description="What the automatic pass and asks by an API token may still send today."
    )
    left_out: int = Field(
        description="Transactions of this call not sent because the limit was reached "
        "(outcome not_asked)."
    )
    resets_at: str = Field(
        description="When the count starts again: the next midnight in the household time "
        "zone, ISO 8601."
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
    limit: AskLimit | None = Field(
        None,
        description="Set when an API token asked, which counts toward the daily limit: where "
        "the day's count stands after this call.",
    )


@router.post(
    "/ask",
    response_model_exclude_none=True,
    responses={
        429: {
            "description": "API token only: today's ai_daily_limit is reached, so nothing "
            "was sent; retry after `Retry-After` seconds (the next midnight in the household "
            "time zone).",
            "headers": {
                "Retry-After": {
                    "description": "Seconds until the day's count starts again.",
                    "schema": {"type": "integer"},
                }
            },
        }
    },
)
def ask(body: AskIn, token: WriteToken, session: DbSession) -> AskOut:
    """Ask the AI provider to categorize the transactions you choose, with or
    without a category (#776). The model is asked directly, one request per
    transaction: rules and payee memory are not consulted. An answer is
    applied under the same confidence floor as the automatic pass. A pending
    transaction is edited in place and a posted one gets a reversal and a
    replacement, with `requested` in its audit provenance. The model may answer
    `transfer`, which is logged and leaves the transaction unchanged. Asked with an
    API token, each transaction sent counts toward `ai_daily_limit` with the
    automatic pass's, dry runs included (#876): 422 when the limit is 0,
    429 with `Retry-After` when today's is already reached, and past the
    limit the rest answer `not_asked` (`limit` says how many and when the
    count starts again). The count is read before each request, so asks
    running at once may pass it by the requests in flight. A person signed
    in to the web app is not limited. 422 when no provider is configured. A
    provider failure ends the asking: transactions already handled keep
    their outcome, the rest answer `not_asked`."""
    try:
        result = service.ask(
            session,
            transaction_ids=body.transaction_ids,
            dry_run=body.dry_run,
            token=token,
            limited=token.kind != "session",
        )
    except service.AskLimitReached as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": str(exc.retry_after)}) from exc
    except LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    if body.dry_run:
        session.rollback()
    else:
        session.commit()
    return AskOut(**result)
