"""Compact read tools: orientation, accounts, transactions, lookups.

Registration happens on import (the ``@audited_tool`` decorator calls
``mcp.tool``), so this module is imported for its side effects by
``purser.mcp.server``. Adding a tool here needs no wiring beyond that.
"""

import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from purser import (
    clearing,
    clock,
    history,
    ledger,
    memos,
    occurrences,
    privacy,
    tags,
    transaction_identity,
)
from purser.db import consistent_read
from purser.decimals import plain
from purser.ledger import SortDirection, SortKey
from purser.ledger import register as register_read
from purser.mcp._registry import _amount, _principal, _run, _token_row, audited_tool
from purser.mcp.tools_skills import skill_index
from purser.models import Account, Transaction
from purser.privacy import NOTHING, Emits


def _balance_of(row: Any) -> Decimal:
    """A ``networth.ReportedBalance``'s balance, 0 for an account with no row."""
    return Decimal(0) if row is None else row.balance


def _method_field(row: Any, *, with_as_of: bool = True) -> dict[str, Any]:
    """`balance_method` (+ `balance_as_of`) keys for a
    ``networth.ReportedBalance``, present ONLY on overlay-valued accounts —
    plain postings accounts stay lighter (token budget). ``describe`` passes
    ``with_as_of=False``: it is the every-session orientation call, so it
    carries the method and leaves the date to
    ``list_accounts``/``account_balance``."""
    if row is None or row.as_of is None:
        return {}
    return {
        "balance_method": row.method,
        **({"balance_as_of": row.as_of.isoformat()} if with_as_of else {}),
    }


def _review_summary(session: Session) -> dict[str, Any]:
    """describe() carries COUNTS and a tool pointer, never rows (decision
    141): how many transactions need review, by reason."""
    from purser import review as review_service

    counts = review_service.counts(session)
    other = counts["uncategorized_other"]
    return {
        "needs_review": counts["total"],
        "uncategorized": counts[review_service.REASON_UNCATEGORIZED],
        "reconciliation_adjustments": counts[review_service.REASON_ADJUSTMENT],
        "tool": "review_batch",
        # Rows with no category that need no review (imported history, #796):
        # not in needs_review; search_transactions q finds them.
        "uncategorized_other": {
            "count": other["count"],
            "oldest_date": _iso(other["oldest_date"]),
            "newest_date": _iso(other["newest_date"]),
            "q": other["q"],
        },
    }


@audited_tool(
    kind="read",
    entity="system",
    scope="read",
    emits=Emits(payee=True, skip=("conventions", "aggregate_tools", "reach")),
)
async def describe() -> dict[str, Any]:
    """Orient in one round-trip: data model, conventions, scopes, how Purser
    is reached (this_machine, home_network, reverse_proxy or unknown), category
    tree, and account list. Call this first in a fresh session."""

    def op(session: Session) -> dict[str, Any]:
        from purser import network
        from purser import networth as networth_service
        from purser.config import get_settings
        from purser.models import Account

        principal = _principal()
        settings = get_settings()
        accounts = list(
            session.execute(
                select(Account).where(Account.is_virtual.is_(False)).order_by(Account.path)
            ).scalars()
        )
        reported = networth_service.reported_balances(session)
        categories = [
            a.path
            for a in session.execute(
                select(Account)
                .where(Account.is_virtual.is_(True), Account.type.in_(ledger.CATEGORY_TYPES))
                .order_by(Account.path)
            ).scalars()
        ]
        return {
            "conventions": {
                "amounts": "decimal strings; negative = money out of the account",
                "balances": (
                    "a hand-valued asset (type property) or a loan is a ledger "
                    "changed by record_value_change and set on a date by "
                    "reconcile_account; brokerage adds its "
                    "latest holdings market value to the postings sum "
                    "(balance_method='postings+holdings'; holdings come from the "
                    "feed or, for holdings_source=manual, from record_position); "
                    "everything else is the postings sum"
                ),
                "spending": (
                    "spending_summary totals are positive-for-spend (category-leg "
                    "convention); search_transactions amounts are negative-for-spend."
                ),
                "tags": (
                    "labels beside the one category; a tag's total is "
                    "spending_summary(tag=...), never summed rows; list_tags lists "
                    "them, set_tags puts them on, only create_tag makes one"
                ),
                "history": (
                    "balance over time: ONE account = balance_history(account, "
                    "period); whole portfolio = net_worth(period); forward-looking "
                    "= forecast_balance(account, days). Never reconstruct a "
                    "balance series by walking transactions."
                ),
                "lifecycle": (
                    "expected -> pending -> posted; an expected or pending row that is "
                    "skipped, voided or taken over by its bank transaction becomes void, as does "
                    "a row joined into a transfer; posted is immutable (a correction or a "
                    "void adds a reversal and a replacement)"
                ),
                "writes": (
                    "write scope: you act with the user's authority, so write "
                    "directly for the user's request; on your own initiative "
                    "propose instead (activate=false on propose_rule, "
                    "propose=true on create_schedule). Every write is audited "
                    "and reversible"
                ),
                "references": (
                    "accounts/categories accept UUID or ltree path; transaction IDs stay "
                    "stable across edits and history lists exact revisions"
                ),
                "disclosure": (
                    "your choice per call: when the question or action does not "
                    "need them, pass withhold=[payee, description, amount] (any "
                    "subset); payees then arrive as py_ references and `withheld` "
                    "names what was left out. Nothing is withheld unless you ask. "
                    "Filter and act with payee references; present(transaction_ids) "
                    "shows the user details without you repeating them. Aggregates "
                    "are always exact"
                ),
                "sync": (
                    "SimpleFIN Bridge allows 24 fetches a day: call trigger_sync "
                    "when the user asks for fresh data, not on every question"
                ),
                "skills": (
                    "step-by-step how-tos for the jobs in `skills`: load one only "
                    "when the task needs it, with read_skill(name) or through the "
                    "MCP Skills extension (skills/list)"
                ),
                "transfers": (
                    "one transaction with two real-account postings; "
                    "update_transaction category='[account path]' converts a row "
                    "into a transfer to that account; a split loan payment "
                    "(confirm_transfer remainder_category) adds one interest/fee posting"
                ),
            },
            "your_scopes": list(principal.scopes),
            # One word (#632): whether other machines can reach this Purser.
            "reach": network.reach_mode(settings.public_url, settings.bind_address),
            "accounts": [
                {
                    "path": a.path,
                    "type": a.type,
                    "currency": a.currency.strip(),
                    "balance": _amount(_balance_of(reported.get(a.id))),
                    "hidden": a.hidden_at is not None,
                    "favorite": a.favorite_at is not None,
                    "closed": a.closed_at is not None,
                    # key present only on overlay-valued accounts (token budget)
                    **_method_field(reported.get(a.id), with_as_of=False),
                }
                for a in accounts
            ],
            "categories": categories,
            # Pointers, not payloads: a count plus the tool that serves it.
            "review": _review_summary(session),
            # Name and description only (#723): the text loads on demand.
            "skills": skill_index(),
            "aggregate_tools": [
                "spending_summary",
                "net_worth",
                "balance_history",
                "forecast_balance",
                "list_recurring",
                "whats_new",
                "list_unmatched",
                "budget_status",
            ],
        }

    return await _run(op)


def _iso(day: Any) -> str | None:
    return day.isoformat() if day is not None else None


@audited_tool(
    kind="read",
    entity="account",
    scope="read",
    emits=Emits(
        external_ids=("[].external_id",), amount=("[].credit_limit", "[].loan_required_payment")
    ),
)
async def list_accounts(include_balances: bool = True) -> list[dict[str, Any]]:
    """Real accounts with current balances (pending+posted) in ledger sign: a
    credit card or loan is negative when owed. path is what other tools take as
    account. Brokerage accounts add their latest holdings market value on top of
    the postings sum (balance_method='postings+holdings', with the snapshot's
    balance_as_of date). For the total use net_worth; for a day in the past,
    account_balance or balance_history.

    closed=true marks an account that takes no new transactions.
    last_reconciled_on is the newest date the account was reconciled to. Credit
    cards carry credit_limit (null when unset). Loans with terms carry
    loan_annual_rate, loan_required_payment and loan_projected_payoff_on. A
    hand-valued asset (type property) carries asset_kind, gain and money_put_in,
    equity when it secures loans, and value_stale=true when its value is older
    than its revalue_after_days. A brokerage account carries investment_kind
    (brokerage, stock_plan, traditional_ira, roth_ira, 401k, roth_401k, hsa,
    529, other), investment_group and tax_treatment (taxable, tax_deferred,
    tax_free), which update_account sets.

    Details:

    last_reconciled_on looks among the reconciliations that still stand
    (information only). asset_kind is house, car and so on. equity is the
    asset's (value plus those loans, ledger sign), with secured_loans (their
    paths). Equity is null for mixed currencies. A secured loan carries
    secured_by (the asset's path). An asset whose value is older than its
    revalue_after_days carries value_stale=true and last_valued. Every asset
    carries gain (the sum of its changes in value) and money_put_in (its
    purchase and transfers); together they are its value.
    loan_projected_payoff_on counts from the balance dated today.
    investment_group is brokerage, retirement or other. transfer_alert gives the
    days in force, whether they follow the default, and the choices."""

    def op(session: Session) -> list[dict[str, Any]]:
        from purser import assets as assets_service
        from purser import loans as loans_service
        from purser import networth as networth_service
        from purser import reconciliation as reconciliation_service
        from purser import transfer_alerts
        from purser.models import Account

        consistent_read(session)
        accounts = list(
            session.execute(
                select(Account).where(Account.is_virtual.is_(False)).order_by(Account.path)
            ).scalars()
        )
        reported = networth_service.reported_balances(session) if include_balances else {}
        reconciled = reconciliation_service.last_reconciled(session, [a.id for a in accounts])
        paths = {a.id: a.path for a in accounts}
        asset_ids = [a.id for a in accounts if a.type in assets_service.ASSET_TYPES]
        asset_rows = assets_service.details_for(session, asset_ids)
        kinds = {account_id: row.kind for account_id, row in asset_rows.items()}
        sums = assets_service.gains(session, asset_ids)
        last = assets_service.last_valued(session, asset_ids)
        today = clock.ledger_today()
        loan_summaries = loans_service.account_summaries(session, accounts, today)
        stale = {
            account_id
            for account_id, row in asset_rows.items()
            if assets_service.is_stale(last.get(account_id), row.revalue_after_days, today)
        }
        equity = (
            assets_service.equities(session, accounts, {k: v.balance for k, v in reported.items()})
            if include_balances
            else {}
        )
        return [
            {
                "id": str(a.id),
                "path": a.path,
                "name": a.name,
                "type": a.type,
                "balance": (_amount(_balance_of(reported.get(a.id))) if include_balances else None),
                # Omitted for agents unless included (#437; scrubbed centrally).
                "external_id": a.external_id,
                "hidden": a.hidden_at is not None,
                "favorite": a.favorite_at is not None,
                "closed": a.closed_at is not None,
                "transfer_alert": transfer_alerts.settings(a),
                **({"credit_limit": _amount(a.credit_limit)} if a.type == "credit_card" else {}),
                **(
                    {
                        "investment_kind": a.investment_kind,
                        "investment_group": a.investment_group,
                        "tax_treatment": a.tax_treatment,
                    }
                    if a.type == "brokerage"
                    else {}
                ),
                **loan_summaries.get(a.id, {}),
                # keys present only on overlay-valued accounts (token budget)
                **(_method_field(reported.get(a.id)) if include_balances else {}),
                # present only on reconciled accounts (token budget)
                **(
                    {"last_reconciled_on": reconciled[a.id].isoformat()}
                    if a.id in reconciled
                    else {}
                ),
                # hand-valued assets and secured loans only (#567)
                **(
                    {
                        "asset_kind": kinds.get(a.id, "other"),
                        "gain": _amount(sums[a.id][1]),
                        "money_put_in": _amount(sums[a.id][0]),
                    }
                    if a.id in kinds
                    else {}
                ),
                **(
                    {
                        "equity": _amount(equity[a.id][0]),
                        "secured_loans": [paths.get(i, str(i)) for i in equity[a.id][1]],
                    }
                    if a.id in equity and equity[a.id][1]
                    else {}
                ),
                **(
                    {"secured_by": paths.get(a.secured_by_id, str(a.secured_by_id))}
                    if a.secured_by_id
                    else {}
                ),
                **(
                    {
                        "value_stale": True,
                        "last_valued": _iso(last.get(a.id)),
                    }
                    if a.id in stale and a.closed_at is None
                    else {}
                ),
            }
            for a in accounts
        ]

    return await _run(op)


# Plaid ships switched off (#1030): this docstring describes the SimpleFIN
# case and Plaid-only values provider-neutrally; restore the Plaid wording
# (git history) when Plaid is released.
@audited_tool(kind="read", entity="connection", scope="read", emits=NOTHING)
async def feed_status(account: str | None = None) -> dict[str, Any]:
    """Bank feed health in one look: one line per bank login with its provider
    (simplefin) and status ok, needs_login or error, how many accounts it
    delivers and how many feed a ledger account, then only the accounts that
    need attention. Use it for "did a new account show up?" or "which bank needs
    me?". Pass account (ledger path or UUID) for one link's state, last
    successful update, problem and recovery.

    A login that needs the person carries action: simplefin_bridge (sign in
    again at SimpleFIN Bridge), or another action a provider reports. Tell the
    person what it says; you cannot act on it. Never ask the person for a bank
    password; they sign in on the feed's or the bank's own page.

    Account problems: not_connected (a feed account no ledger account takes,
    e.g. a newly opened one: its ref goes to map_feed_accounts), stale Nd (the
    bank balance has not updated for N days), an act.* code (the bank failed to
    deliver it), cash_mismatch D (the provider's cash and the balance less
    holdings differ by D), unvested_holdings (holdings counted at their vested
    figures, so the account reads below the broker's balance) and ambiguous_id.

    Details:

    When SimpleFIN Bridge refused Purser's own access, every login of that
    connection reads needs_login with that issue and action simplefin_bridge
    (renew the access at the Bridge). A login whose holdings did not arrive
    shows its issue with status error, and not_read for accounts this version
    does not read. An account the user chose to ignore is not listed as
    not_connected. On a cash_mismatch no cash adjustment was made. With account,
    state is connected, sync_problem or manual, and the answer adds the provider
    and the inclusive start date. Account numbers are never shown."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger
        from purser.feed import inventory, links
        from purser.models import Connection

        if account is None:
            return inventory.feed_status(session)
        target = ledger.resolve_account(session, account)
        connection = session.get(Connection, target.connection_id) if target.connection_id else None
        entry, cause, recovery = (
            links.link_status(session, target, connection) if connection else ({}, None, None)
        )
        provider = connection.provider if connection else None
        return {
            "account": target.path,
            "state": "sync_problem" if cause else "connected" if connection else "manual",
            "provider": provider,
            "institution": entry.get("institution"),
            "last_success_at": entry.get("last_success_at"),
            "cause": cause,
            "message": links.describe(provider, cause) if provider else None,
            "recovery": recovery,
            "feed_start": target.feed_start.isoformat() if target.feed_start else None,
        }

    return await _run(op)


@audited_tool(kind="read", entity="account", scope="read", emits=NOTHING)
async def account_balance(account: str, as_of: str | None = None) -> dict[str, Any]:
    """Point-in-time balance of one real account (UUID or path). Open
    brokerage accounts add their latest
    holdings market value on top of the postings basis (method
    'postings+holdings'); everything else answers from the STORED running
    balances alone (method 'postings'; register semantics: chain-head
    pending+posted rows). as_of is an ISO date, default today; 0 before the
    account's first activity; closed accounts answer their whole history.
    bank_snapshot carries the latest bank-reported and available balances,
    their currency, source timestamp/precision, ingestion time and freshness,
    under the same read scope. Available balance is separate (e.g. remaining
    credit on a card). Its comparison reports live posted and pending-inclusive
    totals through today, the effective/learned/pinned basis, the Purser balance
    minus online balance, the not-cleared count and total, and what no
    transaction explains. matches_either_basis is the separate alert policy.
    Null means unknown/unavailable, never zero. Even with as_of, this
    snapshot is LATEST, not historical bank truth. For a balance over TIME,
    call balance_history instead of looping this."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger as ledger_service
        from purser import networth as networth_service
        from purser.feed.snapshot import account_snapshot

        today = clock.ledger_today()
        consistent_read(session)
        target = ledger_service.resolve_account(session, account)
        if target.is_virtual:
            raise ledger_service.LedgerError(
                f"{target.path} is a category; balances apply to real accounts"
            )
        effective = date.fromisoformat(as_of) if as_of else today
        balance, method, overlay_as_of = networth_service.account_balance_at(
            session, target, effective
        )
        return {
            "account": target.path,
            "as_of": effective.isoformat(),
            "balance": _amount(balance),
            "method": method,
            "currency": target.currency.strip(),
            "bank_snapshot": account_snapshot(session, target, today=today).model_dump(mode="json"),
            # present only when an overlay produced the answer (token budget)
            **({"balance_as_of": overlay_as_of.isoformat()} if overlay_as_of else {}),
        }

    return await _run(op)


@audited_tool(
    kind="read",
    entity="transaction",
    scope="read",
    emits=Emits(
        payee=True,
        description=("did_you_mean", "items[].memo"),
        amount=(
            "items[].amount",
            "items[].amount_source",
            "items[].remainder",
            "items[].transfer_clearing.sides[].amount",
        ),
        balance=("items[].balance", "items[].projected_balance", "register.today_balance"),
    ),
)
async def search_transactions(
    account: str | None = None,
    category: str | None = None,
    payee: str | None = None,
    tag: str | None = None,
    q: str | None = None,
    start: str | None = None,
    end: str | None = None,
    status: list[str] | None = None,
    limit: int = 20,
    offset: int = 0,
    include_voided: bool = False,
    register_view: register_read.RegisterView | None = None,
    forecast_days: Annotated[int | None, Field(ge=0, le=365)] = None,
    register_section: register_read.RegisterSection | None = None,
    sort: SortKey = "date",
    direction: SortDirection = "desc",
) -> dict[str, Any]:
    """Filtered, paginated transactions, newest first. Never sum these rows: use
    spending_summary. Totals by tag come from spending_summary(tag=...).

    q: words all found in payee, description or memo ("phrase"; -word excludes;
    word~ allows one typo; payee: desc: memo: scope one; payee:py_... is that
    payee), plus account:, category:, tag:, amount:>100 or 10..20 (magnitude;
    is:debit|credit), date:2026-10 or 2026-01..2026-03, status:pending,posted,
    [-]is:needs-review.

    Together: tag:maine amount:>100, tag:"work expense", -tag:maine (without
    it). As arguments: account, category, payee, start, end (YYYY-MM-DD) and tag
    (from list_tags; on the transaction or a line; with category, those it
    covers there). status: pending, posted (the default pair), expected, void,
    hand_entered, unmatched or upcoming. limit and offset page.

    amount is negative for money out. With account, amount is that account's net
    movement and balance its RECORDED balance after the row: never derive one by
    summing rows. A transfer carries counterparty, a split row split (how many
    lines; get_transaction has them), and neither a category. Tagged rows carry
    tags, or line_tags for those only a split's lines have.

    Details:

    `balance` is the stored running balance from that account's perspective, the
    same number the register's Balance column shows. With an account, a net
    movement may be zero, and amount and direction searches use that net.

    `counterparty` is the other account's path. With no perspective their
    `amount` is the outgoing leg's amount and `counterparty` is the receiving
    account. A split loan payment (confirm_transfer with remainder_category)
    carries its interest/fee category as `category` and that posting's amount as
    `remainder`. Other multi-posting rows are not transfers. `split` counts
    category and [account] lines; a split row is never a transfer, and
    split_transaction edits its lines.

    A word in q with no hits may add did_you_mean.

    Three values of status are views: hand_entered (open entries a person or an
    agent made, waiting for the bank's transaction), unmatched (the Not cleared
    view through today, including entries waiting for the bank and bank-pending
    rows when the account's online balance leaves them out), and upcoming (plans
    and transactions dated after today). With an account the filter uses that
    account's side. clearing_status and clearing_date describe the displayed
    side when a mark applies; clearing_marked=true when the check is a person's,
    an agent's or a reconcile's mark rather than the bank's (mark_cleared).
    Recorded transfers and splits with account lines also carry
    transfer_clearing, with each account's confirmation, the register label and
    its count, and the confirmation summary. amount_estimated=true marks a
    scheduled payment, planned or entered and waiting for the bank, whose amount
    is an estimate; amount_source says where it comes from.

    include_voided=true also lists the zero rows voids left (void_transaction;
    each carries `voided: true`); they are hidden by default because they move
    nothing.

    register_view=activity reads All activity for one real account.
    forecast_days is 0 (Off) to 365, default 30 for an open account. Future
    recorded rows stay visible at any range. For newest first,
    register_section=ahead reads above Today and history reads below. Omit the
    section for one paged list, including for oldest first. In date order
    today_index places Today before that item on an unsectioned page, or is null
    when the seam is elsewhere. An unsectioned page with only past rows and no
    Today line skips forecasting. sort and direction take the REST orders.
    Date-order ahead rows give a signed projected_balance from the forecast, on
    the account's postings basis. The Today line uses today_balance. Rows
    waiting to clear stay in history. A varying occurrence stays planned through
    the last day of its window. While the forecast settles, projections are null
    and forecast_state is updating. forecast_only_count counts scheduled
    transactions the forecast includes that have no stored row.
    register_view=annotated keeps the usual selection and labels its rows. For
    either new view, next_offset gives the next compact page."""
    from purser import privacy

    withheld = privacy.current_withheld.get() or set()

    def op(session: Session) -> dict[str, Any]:
        from purser import balances as balance_service
        from purser import ledger as ledger_service
        from purser import transfer_clearing
        from purser import transfers as transfer_service
        from purser.core import ledger as core
        from purser.search.textcache import consistent_search

        today = clock.ledger_today()
        forecast_requested = register_read.wants_projection(register_view, register_section, sort)
        date_union = forecast_requested and register_section is None
        page_limit = min(limit, 50)
        try_history = (
            date_union
            and direction == "asc"
            and not (q or start or end or payee or category or tag or status or include_voided)
        )

        type SearchRead = tuple[
            register_read.Activity | None,
            list[Transaction],
            int | None,
            str | None,
            register_read.DatePage | None,
        ]

        def read_page(begin: register_read.SnapshotStart | None, history_probe: bool) -> SearchRead:
            with consistent_search(session, q, start=begin) as text_store:
                activity = register_read.activity_for(
                    session, register_view, account, today, forecast_days, register_section
                )
                rows, total = ledger_service.search_transactions(
                    session,
                    account_ref=account,
                    category_subtree=category,
                    payee=payee,
                    tag=tag,
                    q=q,
                    start=date.fromisoformat(start) if start else None,
                    end=date.fromisoformat(end) if end else None,
                    statuses=status,
                    include_voided=include_voided,
                    limit=page_limit + int(date_union),
                    offset=offset,
                    today=today,
                    snapshot_read=True,
                    text_store=text_store,
                    activity=activity,
                    sort=sort,
                    direction=direction,
                    history_probe=history_probe,
                )
                dated = (
                    register_read.date_page(
                        session,
                        activity,
                        rows,
                        limit=page_limit,
                        direction=direction,
                        first_page=offset == 0,
                    )
                    if date_union and activity is not None
                    else None
                )
                suggestion = None
                if q and total == 0 and not withheld & {"payee", "description"}:
                    suggestion = ledger_service.did_you_mean(
                        session, q, snapshot_read=True, text_store=text_store
                    )
            return activity, rows[:page_limit], total, suggestion, dated

        result, snapshot = register_read.search_snapshot(
            session,
            read_page,
            projection=forecast_requested,
            try_history=try_history,
            days=forecast_days,
        )
        activity, rows, total, suggestion, dated = result
        from purser import voids

        void_info = voids.describe(session, [t.id for t in rows]) if include_voided else {}
        # A perspective account is what makes a running balance meaningful:
        # the same transaction has a different balance in each account it
        # touches. Categories are virtual and have no running-balance rows
        # (DESIGN §3.5), so they get no column at all rather than a column of
        # nulls. resolve_account is safe to call here — search_transactions
        # already resolved the same ref, so an unknown one raised above.
        perspective_id: uuid.UUID | None = None
        perspective: Account | None = None
        balances_map: dict[uuid.UUID, Decimal] = {}
        if account is not None:
            target = (
                activity.account
                if activity is not None
                else ledger_service.resolve_account(session, account)
            )
            if not target.is_virtual:
                perspective = target
                perspective_id = target.id
                balances_map = balance_service.balances_for_transactions(
                    session, target.id, [t.id for t in rows]
                )
        marks = clearing.classify(session, rows, today)
        transfer_states = transfer_clearing.read(session, rows, today)
        notes = memos.memos_for(session, rows)
        tagged = tags.names(session, [t.id for t in rows])
        answers = occurrences.amount_answers(session, rows, perspective_id)
        unmatched = (
            ledger_service.unmatched_kinds(session, rows, perspective_id, today=today)
            if register_view is not None
            else {}
        )
        register_waiting = (
            dated.waiting
            if dated is not None
            else (
                register_read.waiting_rows(
                    session,
                    rows,
                    perspective,
                    today,
                    activity.section if activity else None,
                )
                if register_view is not None
                else set()
            )
        )
        register_late = (
            register_read.late_rows(session, rows, today, register_waiting)
            if register_view is not None
            else set()
        )
        today_index = dated.index if dated is not None else None
        forecast = (
            register_read.read_forecast(session, activity, snapshot)
            if activity is not None
            and forecast_requested
            and (dated is None or dated.needs_forecast)
            else None
        )
        items = []
        for t in rows:
            real = [p for p in t.postings if not p.account.is_virtual]
            virtual = [p for p in t.postings if p.account.is_virtual]
            # Shape, not leg count (decision 62): the same classifier as the
            # REST flat view, so a multi-posting row is never a transfer here.
            shape = transfer_service.transfer_shape(t)
            splits = transfer_service.split_lines(t)
            # The leg this row is seen through (#232): the perspective
            # account's for a register view, else the only real leg, else —
            # for a transfer with no perspective — the outgoing (payer) leg.
            mine = [p for p in real if p.account_id == perspective_id]
            if perspective_id is not None:
                leg = mine[0] if mine else None
            elif t.split_account_id is not None:
                # A split is seen through its own leg (decision 118).
                leg = next((p for p in real if p.account_id == t.split_account_id), None)
            elif len(real) == 1:
                leg = real[0]
            elif shape is not None:
                leg = transfer_service.outgoing_leg(t)
            else:
                leg = None
            amount = leg.amount if leg is not None else None
            if mine:
                amount = sum((p.amount for p in mine), Decimal(0))
            counterparty = (
                next((p.account.path for p in real if leg is not None and p.id != leg.id), None)
                if shape is not None
                else None
            )
            mark = clearing.from_perspective(t, perspective_id, marks)
            items.append(
                {
                    "id": str(t.id),
                    "date": t.date.isoformat(),
                    "amount": _amount(amount),
                    # Only on a planned or entered payment that is one (decision 504).
                    **(
                        {"amount_estimated": True, "amount_source": answers[t.id][1]}
                        if answers.get(t.id, (False, None))[0]
                        else {}
                    ),
                    "payee": t.payee.label if t.payee else None,
                    "category": virtual[0].account.path
                    if len(virtual) == 1 and not splits
                    else None,
                    "status": t.status,
                    # The person's own note (decision 413), only when there is one.
                    **({"memo": notes[t.stable_id]} if t.stable_id in notes else {}),
                    **tagged[t.id],
                    "clearing_status": mark.status if mark else None,
                    "clearing_date": mark.date.isoformat() if mark else None,
                    **({"clearing_marked": True} if mark and mark.marked else {}),
                    # Keys present only on transfers / split loan payments,
                    # so flat rows keep the pinned compact shape.
                    **({"counterparty": counterparty} if counterparty is not None else {}),
                    # Present only on split rows (decision 87).
                    **({"split": splits} if splits else {}),
                    **(
                        {"transfer_clearing": transfer_states[t.id].model_dump(mode="json")}
                        if t.id in transfer_states
                        else {}
                    ),
                    # Present only on a void's zero row (decision 174).
                    **({"voided": True} if t.id in void_info else {}),
                    **(
                        {"remainder": _amount(virtual[0].amount)}
                        if shape is core.TransferShape.SPLIT
                        else {}
                    ),
                    # Key present only under a real-account perspective; null
                    # within it for rows the store does not cover (void,
                    # expected). Matches TransactionOut.balance byte for byte.
                    **(
                        {"balance": _amount(balances_map.get(t.id))}
                        if perspective_id is not None
                        else {}
                    ),
                }
            )
            if register_view is not None:
                state = register_read.row_state(
                    t,
                    today,
                    late=t.id in register_late,
                    voided=t.id in void_info,
                    waiting=t.id in register_waiting,
                )
                items[-1]["register_state"] = state
                if t.schedule_id is not None:
                    items[-1]["schedule_id"] = str(t.schedule_id)
                if t.id in unmatched:
                    items[-1]["unmatched"] = unmatched[t.id]
                if forecast_requested:
                    projected = (
                        forecast.rows.get(t.id)
                        if forecast is not None and state != "void"
                        else None
                    )
                    items[-1]["projected_balance"] = plain(projected.balance) if projected else None
                    items[-1]["projected_balance_date"] = (
                        projected.date.isoformat() if projected else None
                    )
        out: dict[str, Any] = {"total": total, "returned": len(items), "items": items}
        if suggestion is not None:
            out["did_you_mean"] = suggestion
        if activity is not None:
            out["register"] = {
                "today": today.isoformat(),
                "forecast_days": activity.days,
                "forecast_state": forecast.forecast_state if forecast else None,
                "today_balance": (
                    plain(forecast.today_balance)
                    if forecast and (not date_union or today_index is not None)
                    else None
                ),
                "forecast_only_count": forecast.forecast_only_count if forecast else None,
                "today_index": today_index,
            }
        if register_view is not None:
            _fit_register_search(
                out,
                offset,
                first_ahead=(
                    next(
                        (
                            i
                            for i, row in enumerate(rows)
                            if not register_read.in_history(row, today, register_waiting)
                        ),
                        len(rows),
                    )
                    if date_union
                    else None
                ),
            )
        return out

    return await _run(op)


def _fit_register_search(
    out: dict[str, Any], offset: int, *, first_ahead: int | None = None
) -> None:
    """Fit complete opt-in register rows and return the next offset."""
    candidates = out["items"]
    items: list[dict[str, Any]] = []
    out["items"] = items
    register = out.get("register")
    today_index = register["today_index"] if register is not None else None
    today_balance = register["today_balance"] if register is not None else None
    forecast_state = register["forecast_state"] if register is not None else None
    forecast_only_count = register["forecast_only_count"] if register is not None else None

    def set_page_size() -> None:
        out["returned"] = len(items)
        next_offset = offset + len(items)
        out["next_offset"] = next_offset if next_offset < out["total"] else None
        if register is not None and first_ahead is not None:
            reached_today = today_index is not None and today_index <= len(items)
            uses_forecast = reached_today or first_ahead < len(items)
            register["today_index"] = today_index if reached_today else None
            register["today_balance"] = today_balance if reached_today else None
            register["forecast_state"] = forecast_state if uses_forecast else None
            register["forecast_only_count"] = forecast_only_count if uses_forecast else None

    set_page_size()
    if len(json.dumps(out)) > 1900:
        out.pop("did_you_mean", None)
    for item in candidates:
        items.append(item)
        set_page_size()
        if len(json.dumps(out)) <= 1900:
            continue
        if len(items) > 1:
            items.pop()
            set_page_size()
            break
        # Even a long encrypted memo or payee must allow the page to advance.
        out.pop("did_you_mean", None)
        for label in ("memo", "payee", "category", "counterparty", "line_tags", "tags"):
            if len(json.dumps(out)) <= 1900:
                break
            item.pop(label, None)


@audited_tool(
    kind="read",
    entity="transaction",
    scope="read",
    emits=Emits(
        payee=True,
        description=(
            "description",
            "memo",
            "change_note",
            "postings[].memo",
            "split.lines[].memo",
            "void.note",
        ),
        amount=(
            "change_note",
            "postings[].amount",
            "split.lines[].amount",
            "void.amount",
            "merge.covers[].amount",
            "transfer_clearing.sides[].amount",
        ),
    ),
)
async def get_transaction(transaction_id: str) -> dict[str, Any]:
    """Full detail for one transaction: postings, its tags (names, only when it has
    any) and provenance links.

    A split also carries split: its account and its lines ({category, amount,
    memo?, tags?, backing_ids?}, the shape split_transaction takes, so an edit
    can start from it). An account line is a split entry, waiting for that
    account's own bank transaction. unbacked: true means none matches yet, with
    suggestion_id when a split_backing suggestion offers one; no_counterpart:
    true means no bank transaction fits any longer (keep_split_entries, only
    when the person says so); a matched line names its merge_id, and unmerge
    undoes the match; kept: true is one the person kept. backing_ids are the
    bank transactions matched to a line.

    A voided row carries void ({void_id, original_id, note?, amount});
    void_transaction with restore=true undoes it. A bank transaction that
    matches split entries carries merge ({merge_id, covers}). A transfer, or a
    split with account lines, carries transfer_clearing: each side's state, date
    and confirmation source.

    Details:

    The transaction's own tags cover every line of a split. void: the zero row a
    void left and the row it took out both carry it. no_counterpart is history
    its account's bank transactions no longer fit, alone or combined. A matched
    line also carries backed_automatically (a date, when Purser matched it on
    its own). merge's covers is [{transaction_id, date, line, amount}]. A
    planned payment can carry a change_note with the reason it was moved or
    edited. transfer_clearing is there once a transfer is recorded, with the
    register label and the summary."""

    def op(session: Session) -> dict[str, Any]:
        from purser import ledger as ledger_service
        from purser import merges, split_backing, splits, transfer_clearing

        t = ledger_service.get_transaction(
            session, transaction_identity.resolve(session, uuid.UUID(transaction_id))
        )
        own_tags = [tag.name for tag in tags.tags_for(session, [t]).of(t)]
        split: dict[str, Any] = {}
        if t.split_account_id is not None:
            own = splits.own_leg(t)
            states = split_backing.line_states(session, t)
            # Lines (from 1) that are history no bank row fits (decision 228).
            historical = merges.lines_without_counterpart(session, t)

            def state(number: int, line: dict[str, Any]) -> dict[str, Any]:
                if line["kind"] != "account":
                    return {}
                found = states.get((line["target"], line["amount"]), {})
                if line.get("merge_kind") == "kept":
                    return {"kept": True, "merge_id": str(line["merge_id"])}
                merged = {"merge_id": str(line["merge_id"])} if line.get("merge_id") else {}
                if not line["backing_ids"]:
                    return {
                        "unbacked": True,
                        **(
                            {"suggestion_id": str(found["suggestion_id"])}
                            if found.get("suggestion_id")
                            else {}
                        ),
                        **({"no_counterpart": True} if number in historical else {}),
                    }
                auto = found.get("backed_automatically")
                return {
                    **merged,
                    **({"backed_automatically": auto["at"].date().isoformat()} if auto else {}),
                }

            lines = splits.describe_lines(session, t)
            named = _tag_names(session, lines)
            split = {
                "split": {
                    "account": own.account.path if own is not None else None,
                    "lines": [
                        {
                            "category": line["target"],
                            "amount": _amount(line["amount"]),
                            **({"memo": line["memo"]} if line["memo"] else {}),
                            **(
                                {"tags": [named[i] for i in line["tag_ids"]]}
                                if line["tag_ids"]
                                else {}
                            ),
                            **({"takes_difference": True} if line["takes_difference"] else {}),
                            **(
                                {"backing_ids": [str(i) for i in line["backing_ids"]]}
                                if line["kind"] == "account"
                                else {}
                            ),
                            **state(number, line),
                        }
                        for number, line in enumerate(lines, start=1)
                    ],
                }
            }
        from purser import voids

        info = voids.describe(session, [t.id]).get(t.id)
        transfer_state = transfer_clearing.read(session, [t], clock.ledger_today()).get(t.id)
        void: dict[str, Any] = {}
        if info is not None:
            void = {
                "void": {
                    "void_id": str(info.void_id),
                    "original_id": str(info.original_id) if info.original_id else None,
                    **({"note": info.note} if info.note else {}),
                    "amount": _amount(info.amount) if info.amount is not None else None,
                }
            }
        return {
            "id": str(t.id),
            "date": t.date.isoformat(),
            "status": t.status,
            "origin": t.origin,
            "payee": t.payee.label if t.payee else None,
            "description": t.description,
            **({"change_note": t.change_note} if t.change_note else {}),
            **({"memo": memo} if (memo := memos.effective(session, t)) else {}),
            **({"tags": own_tags} if own_tags else {}),
            "postings": [
                {
                    "account": p.account.path,
                    "amount": _amount(p.amount),
                    "currency": p.currency.strip(),
                }
                for p in t.postings
            ],
            "provenance": {
                "content_hash": t.content_hash,
                "schedule_id": str(t.schedule_id) if t.schedule_id else None,
                "source_fetch_id": str(t.source_fetch_id) if t.source_fetch_id else None,
            },
            **split,
            "transfer_clearing": transfer_state.model_dump(mode="json") if transfer_state else None,
            **void,
            **_merge_record(session, t),
        }

    return await _run(op)


def _tag_names(session: Session, lines: list[dict[str, Any]]) -> dict[uuid.UUID, str]:
    """The names of the tags on a split's lines, by id."""
    wanted = {tag_id for line in lines for tag_id in line["tag_ids"]}
    return {tag.id: tag.name for tag in tags.by_ids(session, wanted)}


def _merge_record(session: Session, t: Any) -> dict[str, Any]:
    """``merge`` on a bank transaction that is a merge's record (#1042)."""
    from purser import ledger as ledger_service
    from purser import merges

    if t.split_account_id is not None or not ledger_service.has_clearing_leg(t.postings):
        return {}
    record = merges.merge_of_rows(session, [t.id]).get(t.id)
    if record is None:
        return {}
    return {
        "merge": {
            "merge_id": str(record.id),
            "covers": [
                {
                    "transaction_id": c["transaction_id"],
                    "date": c["date"].isoformat() if c["date"] else None,
                    "line": c["line"],
                    "amount": _amount(c["amount"]),
                }
                for c in merges.covers(session, record)
            ],
        }
    }


# Keys of a history change an MCP answer omits when null.
_LEAN_CHANGE_KEYS = frozenset({"detail", "category_source", "channel", "request_id"})


@audited_tool(kind="read", entity="transaction", scope="read", emits=history.HISTORY_EMITS)
async def get_transaction_history(
    transaction_id: str, cursor: str | None = None, limit: int = history.MCP_DEFAULT_LIMIT
) -> dict[str, Any]:
    """Who or what created a transaction, when, and every later change across
    its correction chain, newest first (the same answer as REST
    GET /transactions/{id}/history). created: {at, source (person, api_token,
    bank_feed, file_import, purser), actor, channel (ui, rest, mcp), feed?,
    file?, purser?}, read from the chain's original row: a bank transaction a token
    recategorized was still created by the bank feed; null when that row is
    not known (corrected more times than one history follows). changes[]: {at, action,
    label, detail, category_source, actor, channel, request_id}. An actor
    names its person to every caller and a token's name only to a caller who
    may manage that token. A change leaves out detail, category_source,
    channel and request_id when they are null. limit 1-50 (default 5); pass
    next_cursor as cursor for older changes. may_be_incomplete: changes may
    be missing (pruned after retention_days, more than one history reads, or
    more corrections than it follows)."""

    def op(session: Session) -> dict[str, Any]:
        caller = _token_row(session, _principal())
        withheld = privacy.current_withheld.get() or set()
        try:
            answer = history.transaction_history(
                session,
                tx_id=uuid.UUID(transaction_id),
                caller=caller,
                cursor=cursor,
                limit=max(1, min(limit, history.MAX_LIMIT)),
                withheld=withheld,
            )
        except history.BadCursor as exc:
            raise ledger.LedgerError(str(exc)) from None
        out = answer.model_dump(mode="json")
        # Lean for an agent: a change's empty optional keys are left out.
        out["changes"] = [
            {k: v for k, v in change.items() if v is not None or k not in _LEAN_CHANGE_KEYS}
            for change in out["changes"]
        ]
        return out

    return await _run(op)


@audited_tool(kind="read", entity="category", scope="read", emits=NOTHING)
async def list_categories(include_descriptions: bool = False) -> list[str] | list[dict[str, Any]]:
    """The category tree as ltree paths (categories are virtual accounts).

    include_descriptions=true returns {path, description} objects instead —
    heavier on tokens; the bare path list is usually enough."""

    def op(session: Session) -> list[str] | list[dict[str, Any]]:
        from purser.models import Account

        accounts = session.execute(
            select(Account)
            .where(Account.is_virtual.is_(True), Account.type.in_(ledger.CATEGORY_TYPES))
            .order_by(Account.path)
        ).scalars()
        if include_descriptions:
            return [{"path": a.path, "description": a.description} for a in accounts]
        return [a.path for a in accounts]

    return await _run(op)


def _lines_out(described: dict[str, Any]) -> dict[str, Any]:
    """A schedule's split lines as a tool answers them: money as strings."""
    return {
        **described,
        "lines": [
            {
                **{key: value for key, value in line.items() if key != "tags"},
                "amount": _amount(line["amount"]),
                **({"tags": [tag.name for tag in line["tags"]]} if line["tags"] else {}),
            }
            for line in described["lines"]
        ],
    }


def _cadence_out(rrule: str) -> dict[str, Any]:
    """A schedule's end and one-time flag (decision 211), only when set: most
    schedules repeat with no end, and the list stays short."""
    from purser.core import forecasting as core_forecasting

    out: dict[str, Any] = {}
    if core_forecasting.is_once(rrule):
        out["once"] = True
    if (ends_on := core_forecasting.rule_until(rrule)) is not None:
        out["ends_on"] = ends_on.isoformat()
    return out


@audited_tool(
    kind="read",
    entity="schedule",
    scope="read",
    emits=Emits(
        payee=True,
        narrative=True,
        description=("[].name", "[].memo", "[].lines[].memo", "[].payee_match_texts[].text"),
        amount=("[].amount", "[].lines[].amount"),
    ),
)
async def list_schedules(status: str | None = None) -> list[dict[str, Any]]:
    """Bill/income schedules with next due dates. name is the label (memo,
    else payee, else the transfer counterparty); payee and memo are the
    fields create_schedule and update_schedule take. A schedule with split
    lines also carries lines, on_difference and difference_target; one with
    an end carries ends_on (the last day an occurrence can fall on), and a
    one-time schedule once: true. One that names the bank's text carries
    payee_match (equals | contains) and payee_match_texts ({text, anywhere}).
    autopost_policy is the ordinary entry choice. With timing_varies=true
    occurrences wait for a bank transaction and timing_window describes
    the next due date's matching window in days. amount_from, estimate_from
    and estimate_count say how the amount is decided (create_schedule), with
    the card's statement_close_day on a payment to one that has it. tags, on
    a schedule or on a line, are what it puts on each transaction."""

    def op(session: Session) -> list[dict[str, Any]]:
        from dataclasses import asdict

        from purser import schedule_lines, schedule_timing, schedules
        from purser.models import Account, Payee, Schedule, ScheduleLine

        stmt = (
            select(Schedule)
            .options(
                selectinload(Schedule.payee).selectinload(Payee.alias_target),
                selectinload(Schedule.lines).selectinload(ScheduleLine.account),
                selectinload(Schedule.lines).selectinload(ScheduleLine.tags),
                selectinload(Schedule.tags),
            )
            .order_by(Schedule.next_due)
        )
        if status is not None:
            stmt = stmt.where(Schedule.status == status)
        rows = list(session.execute(stmt).scalars())
        account_ids = {s.account_id for s in rows} | {
            s.counterparty_account_id for s in rows if s.counterparty_account_id
        }
        paths = (
            {
                a.id: a.path
                for a in session.execute(
                    select(Account).where(Account.id.in_(account_ids))
                ).scalars()
            }
            if account_ids
            else {}
        )
        windows = schedule_timing.next_windows(session, rows)
        return [
            {
                "id": str(s.id),
                "name": schedules.display_label(s),
                "payee": s.payee.label if s.payee is not None else None,
                "memo": s.memo,
                "account": paths.get(s.account_id),
                "rrule": s.rrule,
                "dtstart": s.dtstart.isoformat(),
                "amount": _amount(s.amount),
                **{k: v for k, v in schedules.amount_fields(session, s).items() if v is not None},
                "counterparty": (
                    paths.get(s.counterparty_account_id) if s.counterparty_account_id else None
                ),
                "category": str(s.category_path) if s.category_path else None,
                "next_due": s.next_due.isoformat() if s.next_due else None,
                "autopost_policy": s.autopost_policy,
                "timing_varies": s.timing_varies,
                "timing_window": (
                    {**asdict(window), "due_date": window.due_date.isoformat()}
                    if (window := windows.get(s.id))
                    else None
                ),
                "amount_match": s.amount_match,
                **(
                    {"payee_match": s.payee_match, "payee_match_texts": s.payee_match_texts}
                    if s.payee_match != "automatic"
                    else {}
                ),
                "status": s.status,
                "source": s.source,
                **({"tags": [tag.name for tag in tags.ordered(s.tags)]} if s.tags else {}),
                **(_lines_out(schedule_lines.describe(s)) if s.lines else {}),
                **_cadence_out(s.rrule),
            }
            for s in rows
        ]

    return await _run(op)


@audited_tool(
    kind="read",
    entity="schedule",
    scope="read",
    emits=Emits(amount=("payments[].amount", "payments[].amount_source")),
)
async def preview_schedule_payments(
    schedule_id: str | None = None,
    account: str | None = None,
    counterparty_account: str | None = None,
    rrule: str | None = None,
    dtstart: str | None = None,
    amount: str | None = None,
    amount_from: str | None = None,
    estimate_from: str | None = None,
    estimate_count: int | None = None,
    statement_close_day: int | None = None,
    count: int = 3,
) -> dict[str, Any]:
    """The next payments a schedule plans (count, 1 to 12): each one's date,
    amount, amount_estimated, and amount_source, which says in words with
    its figures where the amount comes from ("Average of the last 6
    statements"). Nothing is saved. With schedule_id it answers for that
    schedule as it stands, or as it would be with the other arguments
    changed, which are update_schedule's. Without one give account and
    rrule, as for create_schedule. A payment with no amount says why. Late
    payments come first."""

    def op(session: Session) -> dict[str, Any]:
        from purser import schedule_form, schedules
        from purser.core import forecasting as core_forecasting
        from purser.ledger import LedgerError
        from purser.match_criteria import Form
        from purser.mcp.tools_write import _amount_choice_arg

        choice = _amount_choice_arg(
            amount, amount_from, estimate_from, estimate_count, new=schedule_id is None
        )
        start = date.fromisoformat(dtstart) if dtstart else None
        where, other, rule, varies = account, counterparty_account, rrule, False
        if schedule_id is not None:
            saved = schedules.get_schedule(session, uuid.UUID(schedule_id))
            where = where or str(saved.account_id)
            if other is None and saved.counterparty_account_id is not None:
                other = str(saved.counterparty_account_id)
            rule, start = rule or saved.rrule, start or saved.dtstart
            varies = saved.timing_varies
        if where is None or rule is None:
            raise LedgerError("send schedule_id, or account and rrule")
        once = core_forecasting.is_once(rule)
        rows = schedule_form.next_payments(
            session,
            Form(
                account=where,
                schedule_id=uuid.UUID(schedule_id) if schedule_id is not None else None,
                rrule=None if once else rule,
                once=once,
                dtstart=start,
                counterparty_account=other,
                timing_varies=varies,
                choice=choice or schedule_form.UNCHANGED,
                statement_close_day=statement_close_day,
                statement_close_day_set=statement_close_day is not None,
            ),
            max(1, min(count, schedule_form.MAX_NEXT_PAYMENTS)),
        )
        return {
            "payments": [
                {
                    "date": row.date.isoformat(),
                    "amount": _amount(row.amount),
                    "amount_estimated": row.estimated,
                    "amount_source": row.source,
                }
                for row in rows
            ]
        }

    return await _run(op)


@audited_tool(
    kind="read",
    entity="schedule",
    scope="read",
    emits=Emits(amount=("history.amount.min", "history.amount.max")),
)
async def get_schedule_history(schedule_id: str) -> dict[str, Any]:
    """Read the figures for one schedule's matched posted payments: count,
    minimum, median and maximum calendar days between payments and from
    their original planned dates, and the range of signed amounts. When
    timing varies, days from plan are null. Uses existing links only."""

    def op(session: Session) -> dict[str, Any]:
        from purser import schedules
        from purser.api.schedules import ScheduleHistory

        schedule = schedules.get_schedule(session, uuid.UUID(schedule_id))
        history = ScheduleHistory.model_validate(schedules.payment_history(session, schedule))
        return {"schedule_id": schedule_id, "history": history.model_dump(mode="json")}

    return await _run(op)


@audited_tool(
    kind="read",
    entity="match",
    scope="read",
    emits=Emits(payee=True, narrative=True, amount=("[].amount",)),
)
async def list_unmatched(direction: str = "expected") -> list[dict[str, Any]]:
    """Unmatched report with aging. direction=expected (the default) lists expected
    and due pending rows awaiting a bank transaction; late=true marks the late
    ones, and attention (late_bill or unmatched_entry) the late ones
    needs_attention lists today. direction=posted lists unexpected spend to
    triage.

    An expected row the matcher has proposed a bank transaction for carries
    has_proposed_match, proposed_posted_id (that bank transaction's id) and
    proposal_id; both ids are absent otherwise. To confirm it, once the person
    agrees: match with expected_id = transaction_id and posted_id =
    proposed_posted_id, or decide_suggestion on its kind='match' card. For a row
    with no proposal, payment_candidates lists the bank transactions that could
    be it.

    Details:

    A manual transaction recorded after the fact is late once its date is
    further back than the household's entry match window, 5 days unless changed,
    plus 2 for the bank transaction to arrive. One no bank feed sends a
    transaction for is never late. A tagged row carries tags (names). attention
    is late_bill, or unmatched_entry for an entry recorded after the fact, a
    late transfer recorded as pending or a scheduled occurrence entered on its
    date that its bank transaction has not confirmed after the same wait; one
    left out until tomorrow (remind_tomorrow) carries remind_on instead."""

    def op(session: Session) -> list[dict[str, Any]]:
        from purser import matching as service

        rows = service.list_unmatched(session, direction=direction)[:25]
        tagged = tags.names(session, [r["transaction_id"] for r in rows])
        return [
            {
                "transaction_id": str(r["transaction_id"]),
                "date": r["date"].isoformat(),
                "amount": _amount(r["amount"]),
                "payee": r["payee"],
                **tagged[r["transaction_id"]],
                "aging_days": r["aging_days"],
                **({"late": True} if r["late"] else {}),
                # Expected rows only (#1188): where needs_attention lists it.
                **({"attention": r["attention"]} if r.get("attention") else {}),
                **({"remind_on": r["remind_on"].isoformat()} if r.get("remind_on") else {}),
                "has_proposed_match": r["has_proposed_match"],
                # Present only when set (guardrail 6).
                **(
                    {
                        "proposed_posted_id": str(r["proposed_posted_id"]),
                        "proposal_id": str(r["proposal_id"]),
                    }
                    if r["proposed_posted_id"] is not None
                    else {}
                ),
            }
            for r in rows
        ]

    return await _run(op)


@audited_tool(kind="read", entity="docs", scope="read", emits=NOTHING)
async def search_docs(query: str, limit: int = 3) -> dict[str, Any]:
    """Search the Purser documentation (setup, how-to guides, REST/MCP
    reference, concepts) and return the most relevant sections with links
    and short excerpts. For questions about operating or integrating
    Purser — not for ledger data (use describe and the aggregate tools)."""
    from purser.config import get_settings
    from purser.mcp import docsearch

    # Pure CPU over the bundled index — no DB session needed; the
    # audited_tool wrapper still records the read on its own session.
    results = docsearch.search(query, max(1, min(int(limit), 5)), get_settings().docs_url)
    if results is None:
        return {"results": [], "note": "no docs index bundled in this build"}
    if not results:
        return {"results": [], "note": "no matches; try different terms or browse the docs site"}
    return {"results": results}


@audited_tool(kind="read", entity="transaction", scope="read", emits=NOTHING)
async def present(transaction_ids: list[str], note: str | None = None) -> dict[str, Any]:
    """Show the user transactions without passing their details through you.
    Returns a link that opens those rows, in full detail and in the order
    given, for the signed-in user in Purser's web app. Reply with the link
    ("your four largest charges this week", then the link) instead of repeating the
    payees, descriptions or amounts. Up to 50 ids; note (200 characters or
    fewer) is shown above the rows. The link carries only ids and the note."""

    def op(session: Session) -> dict[str, Any]:
        from purser.selection import selection_link

        return selection_link(session, transaction_ids, note)

    return await _run(op)


@audited_tool(
    kind="read", entity="account", scope="read", emits=Emits(amount=("statements[].owed",))
)
async def card_statement_cycle(account: str) -> dict[str, Any]:
    """A credit card's statement cycle (path or id): statement_close_day (the
    day of the month its statement closes, or null), suggested_close_day
    with suggestion_source and suggestion_detail (history: the day whose
    closing balance equals most of the card's full payments; statement: the
    day of the latest recorded statement date; none: too few payments), and
    the latest statements (close date, amount owed at the close) once a
    closing day is set. Use it before setting statement_close_day with
    update_account: confirm the suggestion with the user, or take the day
    from a statement. Card payments sized from the statement cycle read
    these statements."""

    def op(session: Session) -> dict[str, Any]:
        from purser import cycles

        card = ledger.resolve_account(session, account)
        return cycles.describe_card(session, card)

    return await _run(op)
