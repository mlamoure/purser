"""Suggestions inbox tools (issue #233, DESIGN decisions 57, 67, 86 and 102).

`list_suggestions` (read) and `decide_suggestion` (write) are the agent's
rendering of the same rows the Needs attention cards show. Nothing here creates a
suggestion: detection, the liability-added hook, `create_schedule` with
`propose=true`, a manual `confirm_transfer`, the matcher and the
transfer-candidate pass after an import do that.
"""

import uuid
from datetime import date as date_type
from typing import Any

from sqlalchemy.orm import Session

from purser import schedule_changes
from purser.mcp._registry import (
    _amount,
    _bank_text_out,
    _principal,
    _run,
    _token_row,
    audited_tool,
)
from purser.privacy import Emits

# What a serialized suggestion carries that minimal disclosure governs
# (suggestions.serialize; a match draft quotes both rows and the variance,
# a transfer_pair draft both bank texts and the amount moved).
SUGGESTION_TEXT = (
    "items[].draft.name",
    *schedule_changes.value_paths("items[].", schedule_changes.DESCRIPTION_FIELDS),
    "items[].draft.label",
    "items[].draft.outgoing_description",
    "items[].draft.incoming_description",
    "items[].evidence_summary.note",
    "items[].draft.lines[].memo",
    "items[].draft.schedule",
    "items[].draft.match_text",
)
SUGGESTION_AMOUNTS = (
    "items[].draft.amount",
    *schedule_changes.value_paths("items[].", schedule_changes.AMOUNT_FIELDS),
    "items[].draft.expected_amount",
    "items[].draft.posted_amount",
    "items[].draft.variance",
    "items[].draft.from_amount",
    "items[].draft.to_amount",
    "items[].draft.template_amount",
    "items[].draft.difference",
    "items[].draft.lines[].amount",
    "items[].draft.pairs[].was",
    "items[].draft.pairs[].now",
    "items[].draft.line_amount",
    "items[].draft.rows[].amount",
    "items[].evidence_summary.amount_range",
    "items[].evidence_summary.latest_amount",
    "items[].evidence_summary.earlier_amount_range",
)


@audited_tool(
    kind="read",
    entity="suggestion",
    scope="read",
    emits=Emits(
        payee=True,
        narrative=True,
        rule_text=True,
        description=SUGGESTION_TEXT,
        amount=SUGGESTION_AMOUNTS,
    ),
)
async def list_suggestions(
    kind: str | None = None,
    account: str | None = None,
    include_snoozed: bool = False,
    limit: int = 10,
    offset: int = 0,
    sort: str = "confidence",
) -> dict[str, Any]:
    """What Purser thinks the person should decide, one card per row;
    decide_suggestion decides it. kind keeps one kind (omit it for all):
    schedule (a detected or proposed recurring bill or transfer),
    schedule_update (a change to an existing schedule), match (an expected bill
    paired with a bank transaction), transfer_pair (two opposite bank
    transactions on two accounts: one transfer?), split (a recommended split of
    a new bank transaction), trade_rule (a rule to mark rows as securities
    trades), split_backing (a bank transaction that may match a split entry) and
    sign_change (a problem, not an offer: the bank re-sent transactions with the
    opposite sign; tell the person, never change a setting yourself).

    Each row carries a headline, the draft accept would apply unchanged, an
    evidence summary and a confidence (null when nothing scored it). On a match,
    failed names what does not agree with the schedule: bank_text, amount or
    date.

    open counts every open row and open_by_kind each kind's, whatever limit
    shows; offset reaches the rest. sort: confidence (default), oldest or
    difference. Snoozed rows are hidden until their date (include_snoozed=true
    shows them).

    Details:

    kind='schedule': detected recurring bills and transfers, agent-proposed
    schedules, payments for a newly added card. kind='schedule_update': changes
    to an existing schedule, with the schedule's currency and the current and
    proposed values. kind='match': an open match proposal — an expected bill
    paired with a bank transaction (draft = both rows' dates and amounts on
    `account`, the variance, and failed: each criterion of the schedule it does
    not meet, bank_text, amount or date; confidence = the match score).
    kind='transfer_pair': two bank transactions of exactly opposite amounts on
    two accounts, close in date, that nothing links automatically — is it one
    transfer? (draft = both rows, from_account/to_account, amount, the dates and
    both bank texts). kind='split': a recommended split — a new bank transaction
    from a payee with a split a person or agent made for a close amount (draft =
    the row, the template split, and the lines to apply: the template's, with
    the amount difference on its largest category line, and an account line's
    one exact backing row when there is exactly one). kind='trade_rule': a rule
    proposed because a row was marked a securities trade — it would mark rows
    like it on that brokerage account the same way (draft = account,
    match_field, match_mode, match_text, direction). kind='sign_change': a
    problem, not an offer — the bank re-sent transactions the ledger holds with
    the opposite sign, so it may have changed how it signs amounts on that
    account (draft = account, count, skipped, imported and pairs: date, was, now
    as the bank sent them). kind='split_backing': a bank transaction (or one
    day's from one fetch) that may match a split entry, a split's waiting
    account line (draft = split_transaction_id, line_target, line_amount,
    account, rows); accept matches them. The headline is one line, naming
    accounts as people know them (the draft keeps their paths, which other tools
    take). The evidence summary has count, first/last, amount range, a
    schedule's earlier amount range, latest amount and possible price change,
    cadence, the proposing agent's note if it left one, and for a trade_rule
    card projected_matches: how many its rule would mark now. confidence is null
    for transfer pairs and agent proposals. sort: confidence (scored first, the
    default), oldest (the order of the Needs attention page and of
    needs_attention), or difference (match cards with the largest difference
    from the scheduled amount first). GET /suggestions/{id} has the full
    evidence."""

    def op(session: Session) -> dict[str, Any]:
        from purser import suggestions as service

        rows = service.list_suggestions(
            session,
            kind=kind,
            account_ref=account,
            include_snoozed=include_snoozed,
            limit=limit,
            offset=offset,
            sort=sort,
        )
        names = service.AccountNames(session)
        # `open` is the inbox's total: the sum of the kinds it lists (#1486).
        by_kind = service.open_counts(session)
        return {
            "open": sum(by_kind.values()),
            "open_by_kind": by_kind,
            "returned": len(rows),
            "items": [service.serialize(session, r, names=names) for r in rows],
        }

    return await _run(op)


@audited_tool(
    kind="write",
    entity="suggestion",
    scope="write",
    emits=Emits(
        payee=True,
        narrative=True,
        rule_text=True,
        description=("match.bank_text.offer",),
        amount=("match.variance",),
    ),
)
async def decide_suggestion(
    suggestion_id: str,
    decision: str,
    edits: dict[str, Any] | None = None,
    note: str | None = None,
    reject_scope: str = "exact",
    snooze_until: str | None = None,
    create_rule: bool = False,
    link_earlier: bool = False,
    confirm_links: int | None = None,
    difference_category: str | None = None,
    keep_for_schedule: bool = False,
) -> dict[str, Any]:
    """Decide a list_suggestions card as the person decided (write scope). decision
    is accept (apply the draft exactly as shown), edit_then_accept (apply it
    with edits), reject or snooze (hidden until snooze_until, YYYY-MM-DD,
    default 30 days).

    What accept does, by kind: schedule makes an active schedule;
    schedule_update changes the existing one; match confirms the bank
    transaction as that payment; transfer_pair makes the two rows one transfer;
    split applies the draft's lines; split_backing matches the bank transactions
    to the split entry; trade_rule makes a DRAFT rule that marks nothing until
    activated; sign_change only acknowledges that the person has seen it.

    edits, for a schedule: name, rrule, dtstart, amount, amount_from,
    estimate_from, estimate_count, payee, category, counterparty_account; for a
    trade_rule: match_field, match_mode, match_text, direction; for a split:
    {"lines": [{target, amount, memo?}]}. The other kinds have nothing to edit.

    reject is durable: Purser never proposes that again.
    reject_scope=counterparty, only when the person wants it, means never
    suggest this payee or counterparty on this account again; the default
    rejects exactly this one.

    Details:

    Accepting a schedule_update withdraws it if the schedule has ended or a
    proposed field changed. A trade_rule's draft is a categorize rule marking
    rows as a securities trade (rule.projected_matches is how many live rows it
    selects); it marks history only through apply-history (dry run first). A
    match suggestion: accept confirms the proposal (match{id, state, variance,
    and bank_text as match answers it} in the result) and reject rejects it for
    good — the matcher never proposes that pair again; it has nothing to edit,
    and a proposal already gone withdraws the suggestion with an error.
    Accepting one takes difference_category and keep_for_schedule as match does.
    A transfer_pair suggestion: accept confirms the two bank transactions as one
    transfer (or joins the bank transaction to the transfer waiting for it), as
    confirm_transfer does (transfer{merged_transaction_id, and its rule or
    repeats}), and reject means "not a transfer": nothing ever links that pair
    automatically; it has nothing to edit, and a pair whose rows moved on
    withdraws it with an error. A split suggestion: accept splits the row with
    the draft's lines (as split_transaction does; split{transaction_id} in the
    result) and edit_then_accept with edits={"lines": [...]} applies changed
    lines, each {target, amount, memo?}: target is the category path or [account
    path] the draft shows (split_transaction says category instead); reject
    (reject_scope= counterparty: never for this payee on this account). A
    sign_change suggestion: accept acknowledges it once the person has seen it
    (nothing else changes; only a newly re-sent row opens it again). A
    split_backing suggestion: accept matches its bank transactions to the split
    entry (they become the record on the account; split_backing{transaction_id,
    backing_ids, and its rule or repeats}); reject means they are not its own,
    remembered (exact only); nothing to edit — merge_split_entries chooses
    others. Accepting a transfer_pair or split_backing card takes create_rule,
    link_earlier and confirm_links as confirm_transfer does.
    reject_scope=counterparty, for a trade_rule, means any trade rule for this
    account; a match or transfer_pair rejects exactly. Nothing auto-accepts."""

    def op(session: Session) -> dict[str, Any]:
        from purser import match_criteria
        from purser import rules as rules_service
        from purser import suggestions as service
        from purser.api.rules import _Accounts, _render_action, _render_predicate
        from purser.models import Match, Rule, Schedule

        token = _token_row(session, _principal())
        outcome = (
            match_criteria.card_text_outcome(session, uuid.UUID(suggestion_id))
            if decision == "accept"
            else None
        )
        try:
            row, created = service.decide(
                session,
                suggestion_id=uuid.UUID(suggestion_id),
                decision=decision,
                token=token,
                edits=edits,
                note=note,
                reject_scope=reject_scope,
                snooze_until=date_type.fromisoformat(snooze_until) if snooze_until else None,
                create_rule=create_rule,
                link_earlier=link_earlier,
                confirm_links=confirm_links,
                difference_category=difference_category,
                keep_for_schedule=keep_for_schedule,
            )
        except service.SuggestionWithdrawn:
            session.commit()  # the withdrawal stands; the card leaves the inbox
            raise
        out: dict[str, Any] = {
            "id": str(row.id),
            "kind": row.kind,
            "status": row.status,
            "decision": decision,
            "snooze_until": row.snooze_until.isoformat() if row.snooze_until else None,
        }
        if isinstance(created, Schedule):
            out["schedule"] = {
                "id": str(created.id),
                "status": created.status,
                "next_due": created.next_due.isoformat() if created.next_due else None,
            }
        elif isinstance(created, Rule):
            accounts = _Accounts(session)
            out["rule"] = {
                "id": str(created.id),
                "state": created.state,
                "when": _render_predicate(created, accounts),
                "then": _render_action(created, accounts),
            }
            out["rule"]["projected_matches"] = rules_service.project_matches(session, created)
            out["rule"]["note"] = (
                "draft: marks nothing until a human activates it on the Rules page; "
                "apply-history then marks past rows, dry run first"
            )
        elif isinstance(created, Match):
            out["match"] = {
                "id": str(created.id),
                "state": created.state,
                "variance": _amount(created.variance),
                **_bank_text_out(token, outcome),
            }
        if row.kind == service.KIND_SPLIT and row.result_entity_id is not None:
            out["split"] = {"transaction_id": str(row.result_entity_id)}
        if row.kind == service.KIND_SPLIT_BACKING and row.result_entity_id is not None:
            out["split_backing"] = {
                "transaction_id": str(row.result_entity_id),
                "backing_ids": [r["id"] for r in (row.draft or {}).get("rows", [])],
            }
            if isinstance(created, service.SplitBackingAccepted):
                out["split_backing"].update(created.outcome.fields(session))
        if isinstance(created, service.TransferPairConfirmed):
            from purser import matching

            out["transfer"] = matching.transfer_confirmation(
                session, created.merged, created.outcome
            )
        return out

    return await _run(op)


@audited_tool(
    kind="write",
    entity="suggestion",
    scope="write",
    emits=Emits(
        payee=True,
        narrative=True,
        rule_text=True,
        description=SUGGESTION_TEXT,
        amount=SUGGESTION_AMOUNTS,
    ),
)
async def detect_schedules(account: str | None = None) -> dict[str, Any]:
    """Scan history for recurring patterns now (the nightly detector does
    this at 07:05 UTC) and land them in the suggestions inbox: one-sided
    payees by cadence, and transfers — card/loan payments, contributions — by
    counterparty account. Nothing activates; rejected patterns and pairs a
    schedule already covers are skipped. account narrows the scan."""

    def op(session: Session) -> dict[str, Any]:
        from purser import schedules as schedules_service
        from purser import suggestions as service

        principal = _principal()
        before = {
            r.id
            for r in service.list_suggestions(
                session, status="all", kind=service.KIND_SCHEDULE, limit=25
            )
        }
        touched = schedules_service.detect_schedules(
            session, actor_token_id=_token_row(session, principal).id, account_ref=account
        )
        created = [r for r in touched if r.id not in before]
        names = service.AccountNames(session)
        return {
            "created": len(created),
            "refreshed": len(touched) - len(created),
            "open": sum(service.open_counts(session).values()),
            "items": [service.serialize(session, r, names=names) for r in touched[:10]],
        }

    return await _run(op)
