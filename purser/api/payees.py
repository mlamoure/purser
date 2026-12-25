"""Payees over REST: completing one as it is typed (#1591, DESIGN §9)."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from purser import ledger, payees
from purser.admin.auth import ReadToken
from purser.api.disclosure import Emits, disclose
from purser.db import DbSession
from purser.live.topics import LEDGER, live

router = APIRouter(prefix="/payees", tags=["payees"])


class PayeeOut(BaseModel):
    payee: str = Field(description="The payee's name, as the ledger spells it.")
    count: int = Field(
        description="Transactions with this payee, in every account. Voided and replaced "
        "rows, scheduled ones that have not happened, and the ones Purser makes itself (a "
        "balance adjustment, a change in value, a starting balance) are not counted."
    )
    last_used: date = Field(description="The date of the latest of them.")
    category: str | None = Field(
        description="With `account`: the path of the category last chosen for this payee in "
        "that account, to offer when the payee is picked. Null when there is none, and "
        "without `account`."
    )


class PayeesOut(BaseModel):
    items: list[PayeeOut] = Field(description="The most relevant first, at most `limit`.")


@router.get("", dependencies=[disclose(Emits(payee=True))])
@live(LEDGER)
def list_payees(
    token: ReadToken,
    session: DbSession,
    q: Annotated[
        str,
        Query(
            max_length=200,
            description="What has been typed: the start of the name or of a word in it, "
            "ignoring case, accents and punctuation. Empty lists the most used payees.",
        ),
    ] = "",
    account: Annotated[
        str | None,
        Query(description="An account id or path: payees used in it come first."),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 8,
) -> PayeesOut:
    """Complete a payee from the ones the ledger already has. Payees used in
    `account` come first, then names that start with `q` before names with a
    later word that does, then the most used and the latest. A payee merged
    into another by a rename rule is listed once, under its new name. A name
    only Purser's own entries carry is not listed. Made to
    be called as someone types: wait for a pause of about 150 ms and drop the
    answer to an earlier text."""
    try:
        found = payees.complete(session, q=q, account_ref=account, limit=limit)
    except ledger.LedgerError as exc:
        code = 404 if isinstance(exc, ledger.NotFoundError) else 422
        raise HTTPException(code, str(exc)) from exc
    return PayeesOut(
        items=[
            PayeeOut(payee=c.payee, count=c.count, last_used=c.last_used, category=c.category)
            for c in found
        ]
    )
