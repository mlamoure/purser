"""Deterministic rule tools (issue #174, DESIGN decision 46).

Registered on import by ``purser.mcp.server``, like the other tool groups.
"""

from decimal import Decimal
from typing import Annotated, Any

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from purser import tags as tag_service
from purser.admin.security import can_read
from purser.mcp._registry import _principal, _run, _token_row, audited_tool, withheld_now
from purser.privacy import Emits

_LIST_CAP = 50
_SAMPLE_CAP = 10

# propose_rule's own words for the rule fields a refusal names (#728).
_ARGUMENTS = {
    "category_id": "category",
    "pair_account_a": "pair_accounts",
    "pair_account_b": "pair_accounts",
    "account_ids": "account",
}


@audited_tool(kind="read", entity="rule", scope="read", emits=Emits(payee=True, rule_text=True))
async def list_rules(state: str | None = None, type: str | None = None) -> dict[str, Any]:
    """Deterministic rules that run on new transactions: categorize, rename,
    transfer links. Returned in EVALUATION order, so which rule wins is
    visible before it fires. state='draft' is the review list for rules an
    agent proposed. A transfer_link
    rule also carries window_days: how many days apart its pair's two legs
    may post and still link; and payee_scope when it links only pairs where
    a leg carries that payee or an alias of it (a payee prefix shows in its
    predicate: a leg's payee starts with it). applied counts the times a
    rule fired: once per row a categorize or rename rule shaped (a run over
    history counts once), once per link (confirm or absorb) a transfer_link
    rule made. Previews and the projected link count at activation never
    count, and an unlink does not take a count back. A transfer_link rule
    reads as a sentence; last_applied is when it last acted. A rename rule
    has a name to show, tags to add, or both: the first match with a name
    names the payee, and every match adds its tags."""

    def op(session: Session) -> dict[str, Any]:
        from purser.api.rules import (
            _Accounts,
            _render_action,
            _render_predicate,
            payee_scope_of,
            window_of,
        )
        from purser.models import Rule

        stmt = (
            select(Rule)
            .options(selectinload(Rule.tags))
            .order_by(Rule.priority, Rule.created_at, Rule.id)
        )
        if state:
            stmt = stmt.where(Rule.state == state)
        if type:
            stmt = stmt.where(Rule.type == type)
        rows = list(session.execute(stmt).scalars())
        accounts = _Accounts(session)
        return {
            "total": len(rows),
            "rules": [
                {
                    "id": str(r.id),
                    "type": r.type,
                    "state": r.state,
                    "priority": r.priority,
                    "when": _render_predicate(r, accounts),
                    "then": _render_action(r, accounts),
                    "applied": r.applied_count,
                    **({"tags": [t.name for t in tag_service.ordered(r.tags)]} if r.tags else {}),
                    **({"sentence": text} if (text := accounts.sentence(r)) else {}),
                    **(
                        {"last_applied": r.last_applied_at.isoformat()}
                        if r.last_applied_at is not None
                        else {}
                    ),
                    # Only a transfer_link rule has a window (decision 66).
                    **({"window_days": window} if (window := window_of(r)) is not None else {}),
                    # ...and maybe a payee scope (decision 67).
                    **(
                        {"payee_scope": scope}
                        if (scope := payee_scope_of(r, accounts)) is not None
                        else {}
                    ),
                }
                for r in rows[:_LIST_CAP]
            ],
            "truncated": max(0, len(rows) - _LIST_CAP),
        }

    return await _run(op)


@audited_tool(
    kind="read",
    entity="rule",
    scope="read",
    emits=Emits(
        payee=True,
        rule_text=True,
        description=("sample[].description",),
        amount=("sample[].amount",),
    ),
)
async def preview_rule(
    match_field: str | None = None,
    match_mode: str | None = None,
    match_text: str | None = None,
    account: str | None = None,
    amount_exact: str | None = None,
    direction: str | None = None,
    pair_accounts: list[str] | None = None,
    window_days: int | None = None,
    effective_from: str | None = None,
) -> dict[str, Any]:
    """Dry-run a rule over history: how many rows it would touch, with a
    small sample. Use this before proposing a rule — the count is what tells
    you whether the predicate is too broad. With pair_accounts (two account
    references) it previews a transfer_link rule instead: links is exactly
    the number of historical pairs activating that rule would link, which is
    the count its activation asks the user to confirm. amount_exact,
    effective_from (YYYY-MM-DD), window_days (0 to 14; default the
    household's transfer window, 5 unless changed: how many days apart the
    two legs may post) and a payee prefix (match_field='payee',
    match_mode='prefix', match_text: a leg's payee starts with it) narrow
    or widen it; split_entries of links are split entries it would match."""

    def op(session: Session) -> dict[str, Any]:
        from datetime import date as date_type

        from purser import ledger as ledger_service
        from purser import rules as rules_service
        from purser.core import rules as core_rules

        since = date_type.fromisoformat(effective_from) if effective_from else None
        exact = Decimal(amount_exact) if amount_exact else None
        if pair_accounts is not None:
            if len(pair_accounts) != 2:
                return {"error": "pair_accounts needs exactly two account references"}
            if any((account, direction)):
                return {
                    "error": "a transfer_link rule's pair is its scope: only amount_exact, "
                    "effective_from, window_days and a payee prefix narrow or widen it"
                }
            try:
                return rules_service.preview_links(
                    session,
                    pair_account_a=ledger_service.resolve_account(session, pair_accounts[0]).id,
                    pair_account_b=ledger_service.resolve_account(session, pair_accounts[1]).id,
                    amount_exact=exact,
                    effective_from=since,
                    window_days=window_days,
                    match_field=match_field,
                    match_mode=match_mode,
                    match_text=match_text,
                    limit=_SAMPLE_CAP,
                )
            except rules_service.RuleError as exc:
                return {"error": str(exc)}
        if window_days is not None:
            return {"error": "window_days applies only to transfer_link rules: pass pair_accounts"}

        account_ids = None
        if account:
            account_ids = frozenset({str(ledger_service.resolve_account(session, account).id)})
        predicate = core_rules.Predicate(
            account_ids=account_ids,
            match_field=core_rules.MatchField(match_field) if match_field else None,
            match_mode=core_rules.MatchMode(match_mode) if match_mode else None,
            match_text=match_text,
            amount_exact=exact,
            direction=core_rules.Direction(direction) if direction else None,
            effective_from=since,
        )
        return rules_service.preview(session, predicate=predicate, limit=_SAMPLE_CAP)

    return await _run(op)


@audited_tool(kind="read", entity="rule", scope="read", emits=Emits(payee=True, rule_text=True))
async def preview_link_rule(transaction_ids: list[str], counts: bool = False) -> dict[str, Any]:
    """The rule a link of these rows would make, before you link them: two
    one-sided rows (or a bank transaction and the transfer waiting for it) as
    confirm_transfer takes them, or a split and the bank transaction(s) matching its
    entry. Answers the transfer_link rule as a sentence and its fields,
    covered_by (a rule that already covers the pair), repeats (the pattern
    repeats: ask the person whether to link it automatically; create_rule on
    the link call), reason (linked_before, would_link) and earlier: N, the
    pairs the rule would link now with no start date (link_earlier with
    confirm_links=N links them). A pair with no payee drafts a rule for
    the whole pair, counted only with counts=true."""

    def op(session: Session) -> dict[str, Any]:
        import uuid

        from purser import link_rules, transaction_identity

        ids = [uuid.UUID(value) for value in transaction_ids]
        resolved = transaction_identity.resolve_many(session, ids)
        answer = link_rules.preview(
            session,
            [resolved.get(row, row) for row in ids],
            counts=counts,
        )
        if answer["rule"] is not None:
            fields = answer["rule"]["fields"]
            answer["rule"]["fields"] = {
                k: (str(v) if v is not None and not isinstance(v, int) else v)
                for k, v in fields.items()
                if v is not None
            }
        if answer["start"] is not None:
            answer["start"] = answer["start"].isoformat()
        return answer

    return await _run(op)


@audited_tool(kind="write", entity="rule", scope="write", emits=Emits(payee=True, rule_text=True))
async def propose_rule(
    type: str,
    category: str | None = None,
    payee_name: str | None = None,
    tags: Annotated[
        list[str] | None,
        Field(
            description="For a rename rule: names from list_tags, put on each new transaction the "
            "rule matches, beside the tags it has; a tag somebody took off stays off. Alone they "
            "tag without renaming. Recorded transactions are not tagged: past_transactions says "
            "how many it would tag ('at least N' when more than 5,000 could match: the newest "
            "5,000 are counted), and set_tags tags those, once the person wants it."
        ),
    ] = None,
    pair_accounts: list[str] | None = None,
    window_days: int | None = None,
    match_field: str | None = None,
    match_mode: str | None = None,
    match_text: str | None = None,
    account: str | None = None,
    amount_exact: str | None = None,
    direction: str | None = None,
    effective_from: str | None = None,
    note: str | None = None,
    priority: int = 100,
    activate: bool = False,
    securities_trade: bool = False,
) -> dict[str, Any]:
    """Create a deterministic rule for new transactions. By default it lands as a
    DRAFT that never runs until the user activates it. Pass activate=true when
    the user asked for this rule; leave it false when it is your own idea. A
    transfer_link rule is always a draft.

    type is one of these, and an argument of another type is refused:
    - categorize: category (a category path, or an account's path to make a
      transfer), or securities_trade=true.
    - rename: payee_name (the friendly name to show), tags (names from list_tags
      to add) or both. To tag from now on without renaming, send tags alone.
    - transfer_link: pair_accounts (two accounts), optionally window_days.

    categorize and rename need a row predicate: match_field (payee | description
    | payee_or_description), match_mode (equals | prefix | contains) and
    match_text together, and optionally account, amount_exact, direction (debit
    | credit) and effective_from (YYYY-MM-DD). To pick a payee's rows use
    match_field='payee': payee_name selects nothing. preview_rule shows what a
    predicate picks.

    Recorded transactions are not tagged: past_transactions says how many the
    rule would tag, and set_tags tags those, once the person wants it.

    Details:

    The user activates a transfer_link rule after confirming how many historical
    pairs it would link. Only amount_exact, effective_from and a payee prefix
    (match_field='payee', match_mode='prefix', match_text: a leg's payee starts
    with it) narrow a transfer_link rule. note and priority fit every type.
    window_days, 0 to 14 (default the household's transfer window), is how many
    days apart a transfer_link pair's two legs may post and still link. Keep it
    as narrow as the bank's actual delay: a wider window reaches more history.
    securities_trade=true (categorize, in place of category) marks matching rows
    as a securities trade (a buy or sell, never spending or income) and needs
    `account`: a brokerage account whose holdings come from the feed. Purser
    never decides by itself which rows are trades; brokers word them differently
    ("YOU BOUGHT", "Buy", "Reinvestment"), so match on the wording this broker
    uses. Preview first."""

    def op(session: Session) -> dict[str, Any]:
        from datetime import date as date_type

        from purser import ledger as ledger_service
        from purser import rules as rules_service
        from purser.api.rules import _Accounts, _render_action, _render_predicate, window_of

        token = _token_row(session, _principal())
        if securities_trade and category:
            return {"error": "securities_trade replaces category: send one or the other"}
        # Which arguments were sent, checked against the type before anything
        # is resolved or written: a wrong combination answers in the tool's
        # own words, never as the database's refusal of the INSERT (#728).
        sent: dict[str, object] = {
            "category_id": category or securities_trade,
            "payee_name": payee_name,
            "tags": tags,
            "pair_account_a": pair_accounts,
            "pair_account_b": pair_accounts,
            "account_ids": account,
            "match_field": match_field,
            "match_mode": match_mode,
            "match_text": match_text,
            "direction": direction,
            "amount_exact": amount_exact,
        }
        try:
            if securities_trade and type in (
                rules_service.TYPE_RENAME,
                rules_service.TYPE_TRANSFER_LINK,
            ):
                raise rules_service.RuleError(
                    "securities_trade is for type='categorize': "
                    + rules_service.takes(type, _ARGUMENTS)
                )
            rules_service.check_fields_for_type(
                type, {field for field, value in sent.items() if value}, names=_ARGUMENTS
            )
        except rules_service.RuleError as exc:
            return {"error": str(exc)}
        fields: dict[str, Any] = {"type": type, "priority": priority}
        if securities_trade:
            fields["category_id"] = ledger_service.securities_account(session).id
        elif category:
            fields["category_id"] = ledger_service.resolve_account(session, category.strip("[]")).id
        if payee_name:
            fields["payee_name"] = payee_name
        if tags:
            fields["tags"] = tag_service.resolve(session, tags)
        if pair_accounts:
            if len(pair_accounts) != 2:
                return {"error": "pair_accounts needs exactly two account references"}
            fields["pair_account_a"] = ledger_service.resolve_account(session, pair_accounts[0]).id
            fields["pair_account_b"] = ledger_service.resolve_account(session, pair_accounts[1]).id
        if account:
            fields["account_ids"] = [ledger_service.resolve_account(session, account).id]
        for key, value in (
            ("match_field", match_field),
            ("match_mode", match_mode),
            ("match_text", match_text),
            ("direction", direction),
            ("note", note),
        ):
            if value:
                fields[key] = value
        if amount_exact:
            fields["amount_exact"] = Decimal(amount_exact)
        if effective_from:
            fields["effective_from"] = date_type.fromisoformat(effective_from)
        if window_days is not None:
            fields["window_days"] = window_days

        try:
            rule = rules_service.create(session, fields=fields, token=token, activate=activate)
        except rules_service.RuleError as exc:
            return {"error": str(exc)}
        accounts = _Accounts(session)
        window = window_of(rule)
        answer: dict[str, Any] = {
            "id": str(rule.id),
            "state": rule.state,
            "when": _render_predicate(rule, accounts),
            "then": _render_action(rule, accounts),
            **({"window_days": window} if window is not None else {}),
            "note": (
                "active — it runs on new and uncategorized rows"
                if rule.state == rules_service.STATE_ACTIVE
                else "draft — the user must activate it before it runs"
            ),
        }
        if rule.tags and can_read(token.scopes):
            # Committed first: counting holds neither the rule nor its tags.
            session.commit()
            count, complete = rules_service.project_tagged(session, rule)
            answer["past_transactions"] = count if complete else f"at least {count}"
        return answer

    return await _run(op)


@audited_tool(kind="read", entity="payee", scope="read", emits=Emits(payee=True))
async def find_payees(q: str = "") -> dict[str, Any]:
    """Find up to 20 existing payees by display name, original name or an alias.
    Each result gives the surviving payee's id, current display name (`payee`),
    whether it has a display correction, and the number of aliases. Show the
    person the name and scope before calling correct_payee_display_name."""

    def op(session: Session) -> dict[str, Any]:
        from dataclasses import asdict

        from purser import payees

        return {
            "items": [
                {**asdict(item), "id": str(item.id)}
                for item in payees.manage(session, q=q, limit=20)
            ]
        }

    return await _run(op)


@audited_tool(kind="write", entity="payee", scope="write", emits=Emits(payee=True))
async def correct_payee_display_name(
    payee_id: str, expected: str, payee: str | None
) -> dict[str, Any]:
    """Explicitly correct an existing payee's display name on past and future
    transactions and schedules, including aliases. Use find_payees for the id
    and the current name (expected). Set payee to the new spelling, or null to
    restore the original. This preserves ledger records and bank matching.
    Confirm the shared scope with the person before calling."""

    def op(session: Session) -> dict[str, Any]:
        from dataclasses import asdict
        from uuid import UUID

        from purser import crypto, ledger, payees, privacy

        try:
            id_ = UUID(payee_id)
        except ValueError as exc:
            raise ledger.LedgerError("Use the payee id returned by find_payees.") from exc
        token = _token_row(session, _principal())
        result = payees.correct_display_name(
            session, payee_id=id_, payee=payee, expected=expected, token=token
        )
        if not can_read(token.scopes):
            return {"id": str(result.id), "corrected": result.corrected}
        label = result.payee
        # The wrapper loaded its name dictionary before the correction existed.
        if privacy.PAYEE in withheld_now():
            label = crypto.payee_ref(result.id)
            privacy.note(left_out=(privacy.PAYEE,))
        return {**asdict(result), "id": str(result.id), "payee": label}

    return await _run(op)
