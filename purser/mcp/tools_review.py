"""Review tools (issue #694, DESIGN §4, decision 141).

Registered on import by ``purser.mcp.server``, like the other tool groups.
"""

import uuid
from typing import Any

from sqlalchemy.orm import Session

from purser.mcp._registry import _principal, _run, _token_row, audited_tool
from purser.privacy import NOTHING, Emits


@audited_tool(
    kind="read",
    entity="transaction",
    scope="read",
    emits=Emits(
        payee=True,
        narrative=True,
        description=("rows[].description",),
        amount=("rows[].amount",),
    ),
)
async def review_batch(
    limit: int = 10, account: str | None = None, reason: str | None = None, offset: int = 0
) -> dict[str, Any]:
    """The transactions that need review, newest first (at most 25 a call),
    with `total` and `remaining` (the rows after this page). reason keeps
    one reason's rows; offset skips the rows of earlier pages, so paging
    with offset reaches every row. A row needs review for one `reason`:
    uncategorized (a bank-sync row with no category: categorize it with
    update_transaction, and propose_rule when the payee will recur) or
    reconciliation_adjustment (the difference a reconcile posted: recategorize
    or split it to what it really was, or accept_reconciliation_adjustment
    when it is right as it is). Each row carries its account, payee,
    description, amount, status and category. A fixed row leaves the list by
    itself."""

    def op(session: Session) -> dict[str, Any]:
        from purser import review as review_service

        return review_service.batch(
            session, limit=limit, account_ref=account, reason=reason, offset=offset
        )

    return await _run(op)


@audited_tool(kind="write", entity="account", scope="write", emits=NOTHING)
async def accept_reconciliation_adjustment(
    transaction_id: str, note: str | None = None
) -> dict[str, Any]:
    """Accept a reconciliation adjustment as it is (write scope), so it no
    longer needs review: use it when the difference a reconcile posted is
    right and nothing explains it better (otherwise recategorize or split the
    row). transaction_id is the adjustment (review_batch reason
    reconciliation_adjustment). note (200 characters or fewer) says why: it
    goes on the audit record and is shown in the row's history
    (get_transaction_history) to every caller who may read the row.
    Idempotent: created=false when it was already accepted. A row that is no
    reconciliation adjustment is refused."""

    def op(session: Session) -> dict[str, Any]:
        from purser import reconciliation

        accepted = reconciliation.accept_adjustment(
            session,
            tx_id=uuid.UUID(transaction_id),
            token=_token_row(session, _principal()),
            note=note,
        )
        return {
            "reconciliation_id": str(accepted.reconciliation_id),
            "account_id": str(accepted.account_id),
            "adjustment_tx_id": str(accepted.adjustment_tx_id),
            "accepted_at": accepted.accepted_at.isoformat(),
            "created": accepted.created,
        }

    return await _run(op)


@audited_tool(kind="write", entity="transaction", scope="write", emits=NOTHING)
async def recategorize_with_ai(transaction_ids: list[str], dry_run: bool = False) -> dict[str, Any]:
    """Ask the AI provider the person configured to categorize the
    transactions you choose, with or without a category (write scope; 1 to
    100 ids a call). Use it when the person asks for the model's answer on
    particular rows; when you know the category yourself, set it with
    update_transaction. Each transaction is one request from Purser to that
    provider (its payee, description and amount, and the category and
    account names). The model is asked directly: rules and earlier choices
    for the payee are not consulted. Each transaction sent, dry runs
    included, counts toward the daily limit automatic categorization uses:
    the call is refused when the limit is 0 or already reached, and past
    the limit the rest answer not_asked (limit: left_out, remaining_today,
    resets_at). An
    answer is applied only at or above the
    confidence floor (at least 0.85 for a transfer, shown as [account path]):
    a pending transaction changes in place, a posted one becomes a reversal
    plus a replacement, and current_id is the transaction that carries the
    category now. results has one entry per id, in order, with outcome:
    changed (old_category, new_category, confidence), unchanged (the model
    chose the category it has), below_confidence (suggested_category,
    confidence, threshold; nothing written), no_answer (the reply was
    unusable), refused (the transaction cannot take the answer; reason),
    skipped (never sent: a split, a transfer, a securities trade, a balance
    adjustment or starting balance, a closed account, a replaced or unknown
    transaction; reason) or not_asked (never sent: today's limit was
    reached, or the provider failed and provider_error says how; reason).
    counts totals the outcomes and asked is how many the provider answered.
    dry_run=true asks and answers without changing any category; each
    answer is still recorded. Refused when no AI provider is
    configured (Settings -> Categories -> AI categorization)."""

    def op(session: Session) -> dict[str, Any]:
        from purser import categorize

        result = categorize.ask(
            session,
            transaction_ids=transaction_ids,
            dry_run=dry_run,
            token=_token_row(session, _principal()),
            limited=True,
        )
        if dry_run:
            session.rollback()
        return result

    return await _run(op)


# categorize_transactions lists at most this many refused ids (DESIGN §10).
REFUSED_IDS_LISTED = 50
UNLISTED_HINT = (
    "refused_unlisted refused rows are counted but not listed: send the rows not "
    "answered for again with dry_run=true to see their reasons"
)


@audited_tool(kind="write", entity="transaction", scope="write", emits=NOTHING)
async def categorize_transactions(
    rows: list[dict[str, str]] | None = None,
    transaction_ids: list[str] | None = None,
    category: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Give many transactions their category in one call (write scope; 1 to
    500 a call): rows=[{transaction_id, category}, ...], or transaction_ids
    with one category for all of them. Use it to clear a backlog you and
    the person have decided on (a list of rows that share nothing but the
    decision); when every row from a payee should get the category, a rule
    is the better tool (propose_rule). Each row is categorized as
    update_transaction would with a category: a pending row in place, a
    posted one by a reversal and a replacement, one audit record each.
    category takes a category path or id; a [account] transfer target is
    refused here (update_transaction, one row at a time). A refused row
    never stops the others: splits, transfers, closed accounts, rows a later
    row replaced, voided rows, Purser's own entries and unknown ids are
    refused with a reason. The answer is counts (changed, unchanged:
    already that category, refused) and refused: each reason with its count
    and its transaction_ids (the first 50 refused ids in all; refused_unlisted
    counts the rest, and hint says how to see their reasons). After a lost
    answer, a repeat answers the posted rows already changed as refused ("a
    later row replaced this one"), not changed. batch_id ties the call's
    audit records together (an administrator can find them by it). Every
    row the call names stays locked until it ends, changed or not; on a
    slow host send smaller batches. dry_run=true checks every row and writes nothing."""

    def op(session: Session) -> dict[str, Any]:
        from purser import categorize

        result = categorize.set_categories(
            session,
            rows=categorize.requested_rows(
                rows=rows, transaction_ids=transaction_ids, category=category
            ),
            token=_token_row(session, _principal()),
            dry_run=dry_run,
        )
        # The refused rows by reason, in the order met, each reason with
        # its count and the first ids: at most REFUSED_IDS_LISTED ids in
        # all, so a retry of 500 refused rows stays a short answer.
        groups: dict[str, dict[str, Any]] = {}
        listed = 0
        for row in result["results"]:
            if row["result"] != categorize.SET_REFUSED:
                continue
            group = groups.setdefault(
                row["reason"], {"reason": row["reason"], "count": 0, "transaction_ids": []}
            )
            group["count"] += 1
            if listed < REFUSED_IDS_LISTED:
                group["transaction_ids"].append(row["transaction_id"])
                listed += 1
        out: dict[str, Any] = {
            "dry_run": result["dry_run"],
            "batch_id": result["batch_id"],
            "counts": result["counts"],
            "refused": list(groups.values()),
        }
        unlisted = result["counts"][categorize.SET_REFUSED] - listed
        if unlisted:
            out["refused_unlisted"] = unlisted
            out["hint"] = UNLISTED_HINT
        return out

    return await _run(op)
