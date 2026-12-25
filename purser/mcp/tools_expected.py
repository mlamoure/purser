"""Late bills and unmatched entries: what an agent does with one (#1188,
decision 231). The service is ``purser.expected``; ``needs_attention``'s
items name these calls in their ``actions``. Registered on import."""

import uuid
from datetime import date as date_type
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from purser import transaction_identity
from purser.mcp._registry import _amount, _principal, _run, _token_row, audited_tool
from purser.privacy import NOTHING, Emits


@audited_tool(
    kind="read",
    entity="transaction",
    scope="read",
    emits=Emits(
        payee=True,
        description=("rows[].description",),
        amount=("rows[].amount", "rows[].amount_difference"),
    ),
)
async def payment_candidates(transaction_id: str, days: int | None = None) -> dict[str, Any]:
    """The posted bank rows that could match an open expected row (a late
    bill, an unmatched entry), best first: on one of its accounts, same
    direction and currency, matched to nothing else, dated at most days from
    it. Omit days
    for the window the matcher checks on its own (automatic_days); when the
    right row is not listed, call again with days = wider_days ("search more
    dates", up to 365). A row of exactly the amount comes first, then the
    rows whose payee, amount and date agree best; days_apart and
    amount_difference are bank minus expected. Compare payee, date and
    amount with the person, then call match(expected_id =
    transaction_id, posted_id = the row's transaction_id): an explicit match
    pairs them however late or different the amount. Nothing here changes
    what matches on its own. At most 10 rows; truncated says more were
    found."""

    def op(session: Session) -> dict[str, Any]:
        from purser import expected

        found = expected.candidates(
            session,
            tx_id=transaction_identity.resolve(
                session, uuid.UUID(transaction_id), role="occurrence"
            ),
            days=days,
        )
        shown = found["rows"][:10]
        return {
            "transaction_id": str(found["transaction_id"]),
            "days": found["days"],
            "automatic_days": found["automatic_days"],
            "wider_days": found["wider_days"],
            "rows": [
                {
                    "transaction_id": str(r["transaction_id"]),
                    "account": r["account_name"],
                    "date": r["date"].isoformat(),
                    "amount": _amount(r["amount"]),
                    **({"payee": r["payee"]} if r["payee"] else {}),
                    **({"description": r["description"]} if r["description"] else {}),
                    "status": r["status"],
                    "days_apart": r["days_apart"],
                    "amount_difference": _amount(r["amount_difference"]),
                    **({} if r["in_automatic_window"] else {"outside_automatic_window": True}),
                }
                for r in shown
            ],
            "truncated": found["truncated"] or len(found["rows"]) > len(shown),
        }

    return await _run(op)


@audited_tool(kind="write", entity="transaction", scope="write", emits=NOTHING)
async def settle_expected(
    transaction_id: str, amount: str | None = None, date: str | None = None
) -> dict[str, Any]:
    """Record an expected row as paid with what was actually paid (write
    scope): "Mark paid", "Mark received" and "Record transfer" for a row on
    an account with no bank feed, where no bank row will come to match.
    amount is the leg on the row's own account, signed as the row shows it
    (a bill paid from checking: -64.18); date is YYYY-MM-DD. Each replaces
    the planned value when it differs (both legs of a transfer move); omit
    one to keep it. The row itself is then posted, once and whole: a repeat
    is refused, saying what happened to it. Refused on an account with a bank
    feed (use payment_candidates and match: the bank's row would count the
    payment a second time), while a match is proposed for the occurrence
    (match_proposed: confirm or reject it first), for a date after today, and for an amount
    of the opposite sign."""

    def op(session: Session) -> dict[str, Any]:
        from purser import due_entries, expected
        from purser.ledger import LedgerError

        try:
            tx = expected.settle(
                session,
                tx_id=transaction_identity.resolve(
                    session, uuid.UUID(transaction_id), role="occurrence"
                ),
                token=_token_row(session, _principal()),
                amount=Decimal(amount) if amount is not None else None,
                date=date_type.fromisoformat(date) if date else None,
            )
        except due_entries.MatchProposed as exc:
            ids = ", ".join(f"{name}: {value}" for name, value in exc.ids.items())
            raise LedgerError(f"{exc.code}: {exc} ({ids})") from exc
        return {"transaction_id": str(tx.id), "status": tx.status, "date": tx.date.isoformat()}

    return await _run(op)


@audited_tool(kind="write", entity="transaction", scope="write", emits=NOTHING)
async def reschedule_expected(transaction_id: str, date: str) -> dict[str, Any]:
    """Change the expected date of one open expected row (write scope):
    "Change expected date" on a late bill. date is YYYY-MM-DD. Only this
    row moves: a schedule's occurrence keeps its slot and is pinned, so the
    series is unchanged and the rule does not move it back (undo with
    reset_instance). The forecast and the dates the matcher checks follow
    the new date. A row that is no longer open is refused, saying what
    happened to it."""

    def op(session: Session) -> dict[str, Any]:
        from purser import expected

        tx = expected.reschedule(
            session,
            tx_id=transaction_identity.resolve(
                session, uuid.UUID(transaction_id), role="occurrence"
            ),
            date=date_type.fromisoformat(date),
            token=_token_row(session, _principal()),
        )
        return {
            "transaction_id": str(tx.id),
            "date": tx.date.isoformat(),
            "pinned": tx.schedule_pinned_at is not None,
        }

    return await _run(op)


@audited_tool(kind="write", entity="transaction", scope="write", emits=NOTHING)
async def remind_tomorrow(transaction_id: str) -> dict[str, Any]:
    """Leave a late bill or an unmatched entry out of needs_attention until
    the next ledger day (write scope): "Remind me tomorrow". Nothing else
    changes: its date, the forecast and what may match it are as before, and
    list_unmatched still lists it (with remind_on). It is listed again from
    remind_on if it is still open."""

    def op(session: Session) -> dict[str, Any]:
        from purser import expected

        tx = expected.remind(
            session,
            tx_id=transaction_identity.resolve(
                session, uuid.UUID(transaction_id), role="occurrence"
            ),
            token=_token_row(session, _principal()),
        )
        assert tx.remind_on is not None
        return {"transaction_id": str(tx.id), "remind_on": tx.remind_on.isoformat()}

    return await _run(op)
