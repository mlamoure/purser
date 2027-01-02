"""Every MCP tool's display title and behaviour hints, in one table (issue #718,
decision 147).

``audited_tool`` looks a tool up here when it registers it and publishes the
title and all four MCP tool annotations. A tool with no entry fails at import,
and an entry with no tool fails ``tests/test_mcp_toolmeta.py``: the same
no-default structure as ``scope`` and ``emits``, kept in one file so adding a
tool touches its module, this table and ``EXPECTED_TOOLS``.

The hints follow the MCP definitions (specification 2026-07-28, server/tools):

- ``readOnlyHint`` is never written here. It is derived from the tool's audit
  ``kind``: a ``kind="read"`` tool writes nothing but its audit call row
  (``tests/test_mcp_toolmeta.py`` proves it for every read tool against a
  seeded instance), so it takes a :func:`read` entry and is published as
  read-only, not destructive and idempotent. A ``kind="write"`` tool takes a
  :func:`write` entry.
- ``destructive``: False only when every call is purely additive (it records
  something new and changes nothing already recorded). True when a call can
  remove, void, reverse, replace or overwrite something: a row, a figure, a
  label, a setting, a decision.
- ``idempotent``: True only when repeating the call with the same arguments
  changes nothing more (the audit log records every call regardless). A
  repeat that is refused (already reversed, already voided) counts as no
  change. A repeat that appends an event, refreshes a suggestion or archives
  another feed fetch does not.
- ``open_world``: True only when the call reaches a system outside Purser
  (the SimpleFIN bank feed, the AI provider the person configured). Events a
  call emits reach webhooks later through the worker, not through the call,
  so they do not count.

Each write entry that sets a hint to True says why in the comment above it.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolMeta:
    title: str
    # None on a read tool: read-only implies not destructive and idempotent.
    destructive: bool | None
    idempotent: bool | None
    open_world: bool


def read(title: str, *, open_world: bool) -> ToolMeta:
    """A tool whose audit kind is ``read``: it writes nothing but its audit row."""
    return ToolMeta(title=title, destructive=None, idempotent=None, open_world=open_world)


def write(title: str, *, destructive: bool, idempotent: bool, open_world: bool) -> ToolMeta:
    """A tool whose audit kind is ``write``; every hint is stated."""
    return ToolMeta(
        title=title, destructive=destructive, idempotent=idempotent, open_world=open_world
    )


TOOLS: dict[str, ToolMeta] = {
    # tools_agent_requests.py
    "list_agent_requests": read("List agent requests", open_world=False),
    "claim_agent_request": write(
        "Claim an agent request", destructive=False, idempotent=True, open_world=False
    ),
    "post_agent_activity": write(
        "Post agent activity", destructive=False, idempotent=False, open_world=False
    ),
    "answer_agent_request": write(
        "Answer an agent request", destructive=False, idempotent=True, open_world=False
    ),
    "release_agent_request": write(
        "Release an agent request", destructive=False, idempotent=True, open_world=False
    ),
    "agent_request_changes": read("Inspect agent request changes", open_world=False),
    # resources.py
    "read_series": read("Read a series", open_world=False),
    # tools_loans.py
    "set_loan_terms": write("Set loan terms", destructive=True, idempotent=True, open_world=False),
    "record_rate_change": write(
        "Record a loan rate change", destructive=True, idempotent=True, open_world=False
    ),
    "loan_payoff": read("Compare loan payoff plans", open_world=False),
    "account_equity": read("Read property equity and what built it", open_world=False),
    # tools_read.py
    "describe": read("Describe Purser", open_world=False),
    "list_accounts": read("List accounts", open_world=False),
    "feed_status": read("Bank feed status", open_world=False),
    "account_balance": read("Account balance", open_world=False),
    "search_transactions": read("Search transactions", open_world=False),
    "get_transaction": read("Get a transaction", open_world=False),
    "get_transaction_history": read("Get a transaction's history", open_world=False),
    "list_categories": read("List categories", open_world=False),
    "get_schedule_history": read("Schedule payment history", open_world=False),
    "list_schedules": read("List schedules", open_world=False),
    "preview_schedule_payments": read("Preview a schedule's payments", open_world=False),
    "list_unmatched": read("Unmatched transactions", open_world=False),
    "search_docs": read("Search the documentation", open_world=False),
    "present": read("Show transactions to the user", open_world=False),
    "card_statement_cycle": read("Card statement cycle", open_world=False),
    # tools_attention.py
    "needs_attention": read("Needs attention", open_world=False),
    # destructive: reject rejects every open card of a type for good (#1192).
    # Not idempotent: a later snooze moves the day it shows again.
    "dismiss_recommendation": write(
        "Dismiss a recommendation", destructive=True, idempotent=False, open_world=False
    ),
    "attention_details": read("Needs attention details", open_world=False),
    # tools_expected.py (#1188)
    "payment_candidates": read("Find the payment for an expected row", open_world=False),
    # destructive: posts the row, replacing its planned amount and date.
    # idempotent: a repeat is refused (no longer open).
    "settle_expected": write(
        "Mark an expected row paid", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: replaces the row's date and pins an occurrence.
    # idempotent: the same date again changes nothing.
    "reschedule_expected": write(
        "Change an expected date", destructive=True, idempotent=True, open_world=False
    ),
    # Only hides the row from the attention list until the next day.
    "remind_tomorrow": write(
        "Remind me tomorrow", destructive=False, idempotent=True, open_world=False
    ),
    # tools_analytics.py
    "spending_summary": read("Spending summary", open_world=False),
    "net_worth": read("Net worth", open_world=False),
    "forecast_balance": read("Forecast a balance", open_world=False),
    "list_recurring": read("Recurring bills and subscriptions", open_world=False),
    "tax_summary": read("Tax summary", open_world=False),
    "sell_estimate": read("Sell estimate", open_world=False),
    "whats_new": read("What's new", open_world=False),
    "balance_history": read("Balance history", open_world=False),
    # tools_budgets.py
    "list_budgets": read("List budgets", open_world=False),
    "budget_status": read("Budget status", open_world=False),
    "suggest_budget": read("Suggest a budget", open_world=False),
    # destructive: removes lines, replaces targets, archives, replaces the active budget.
    "save_budget": write("Save a budget", destructive=True, idempotent=False, open_world=False),
    # tools_assets.py
    "record_value_change": write(
        "Record an asset value change", destructive=False, idempotent=False, open_world=False
    ),
    # destructive: a reversal pair takes the change back. idempotent: a repeat is
    # refused (the change is already corrected).
    "reverse_value_change": write(
        "Reverse an asset value change", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: closes the account at zero. idempotent: a repeat is refused (closed).
    "dispose_asset": write(
        "Sell or write off an asset", destructive=True, idempotent=True, open_world=False
    ),
    # tools_holdings.py
    "list_holdings": read("List holdings", open_world=False),
    "investment_performance": read("Investment performance", open_world=False),
    "asset_mix": read("Asset mix", open_world=False),
    # destructive: a set_quantity event replaces the count held from as_of and can
    # make the basis unknown.
    "record_position": write(
        "Record a position", destructive=True, idempotent=False, open_world=False
    ),
    # destructive: transaction_id links the broker's own cash row, which takes a new
    # category.
    "record_sale": write("Record a sale", destructive=True, idempotent=False, open_world=False),
    # destructive: transaction_id links the broker's own cash row, which takes a new
    # category, and a linked lot with no basis takes the buy's cost.
    "record_buy": write("Record a purchase", destructive=True, idempotent=False, open_world=False),
    # destructive: divides every lot's basis per share and can link the broker's cash
    # row. idempotent: a second split on the same day is refused.
    "record_split": write(
        "Record a stock split", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: its trades link the broker's cash rows as record_sale and
    # record_buy do. idempotent: the exact request again answers the first commit.
    "record_position_events": write(
        "Record position events", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: the closed lot counts no more. idempotent: a repeat is refused
    # (already voided).
    "void_closed_lot": write(
        "Void a closed lot", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: a reversal makes the event count no more and corrects its cash.
    # idempotent: a repeat is refused (already reversed).
    "reverse_position_event": write(
        "Reverse a position event", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: clears the position's close. idempotent: a repeat is refused
    # (only a closed position reopens).
    "reopen_position": write(
        "Reopen a position", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: replaces an earlier manual close of that date.
    "record_price": write("Record a price", destructive=True, idempotent=False, open_world=False),
    # destructive: a changed type or pair forgets what the providers answered;
    # a mix replaces the stored one. idempotent: the same settings again
    # change nothing.
    "set_symbol_settings": write(
        "Set a symbol's pricing and asset mix",
        destructive=True,
        idempotent=True,
        open_world=False,
    ),
    # destructive: replaces or clears the scope's target. idempotent: the
    # same target again changes nothing.
    "set_target_mix": write(
        "Set a target asset mix", destructive=True, idempotent=True, open_world=False
    ),
    # tools_lots.py
    "list_lots": read("List tax lots", open_world=False),
    "list_awards": read("List equity awards", open_world=False),
    "realized_gains": read("Realized gains", open_world=False),
    # destructive: basis_policy='replace' takes the broker's basis over the recorded
    # one. idempotent: an exact repeat is a no-op.
    "upsert_lots": write("Capture tax lots", destructive=True, idempotent=True, open_world=False),
    # destructive: a re-estimated scheduled quantity replaces the recorded one.
    # idempotent: an exact repeat is a no-op.
    "upsert_awards": write(
        "Capture equity awards", destructive=True, idempotent=True, open_world=False
    ),
    # idempotent: the same vest with the same figures again is already_recorded.
    "record_vest": write("Record a vest", destructive=False, idempotent=True, open_world=False),
    "record_transfer_out": write(
        "Record shares transferred out", destructive=False, idempotent=False, open_world=False
    ),
    # destructive: the lot stops counting. idempotent: a repeat is refused (voided).
    "void_lot": write("Void a lot", destructive=True, idempotent=True, open_world=False),
    # destructive: overwrites the lot's basis.
    "correct_lot_basis": write(
        "Correct a lot's basis or name", destructive=True, idempotent=False, open_world=False
    ),
    # destructive: replaces the award's name or note.
    "update_award": write("Rename an award", destructive=True, idempotent=False, open_world=False),
    # destructive: forfeits a vest or unlinks it from its lot. idempotent: setting the
    # status it already has changes nothing.
    "update_award_vest": write(
        "Update an award vest", destructive=True, idempotent=True, open_world=False
    ),
    # tools_occurrences.py
    "get_schedule_occurrence": read("Schedule occurrence", open_world=False),
    # destructive: new evidence supersedes the occurrence's current certainty.
    "update_occurrence_certainty": write(
        "Set occurrence evidence", destructive=True, idempotent=False, open_world=False
    ),
    # tools_review.py
    "review_batch": read("Transactions to review", open_world=False),
    # idempotent: an accepted adjustment answers created=false.
    "accept_reconciliation_adjustment": write(
        "Accept a reconciliation adjustment", destructive=False, idempotent=True, open_world=False
    ),
    # destructive: a changed category replaces the one the row had (a posted row
    # by a reversal and a replacement). open_world: each transaction is one
    # request to the AI provider the person configured.
    "recategorize_with_ai": write(
        "Ask the AI to categorize", destructive=True, idempotent=False, open_world=True
    ),
    # destructive: a changed category replaces the one the row had (a posted row
    # by a reversal and a replacement). idempotent: a repeat writes nothing more
    # (a pending row answers unchanged, a corrected posted row is refused).
    "categorize_transactions": write(
        "Categorize many transactions", destructive=True, idempotent=True, open_world=False
    ),
    # tools_tags.py
    "list_tags": read("List tags", open_world=False),
    # idempotent: a repeat is refused, the name being taken.
    "create_tag": write("Create a tag", destructive=False, idempotent=True, open_world=False),
    # destructive: it takes tags off. idempotent: storage-based; a repeat
    # changes nothing and writes no audit row.
    "set_tags": write(
        "Put tags on transactions", destructive=True, idempotent=True, open_world=False
    ),
    # tools_rules.py
    "list_rules": read("List rules", open_world=False),
    "find_payees": read("Find payees", open_world=False),
    "correct_payee_display_name": write(
        "Correct payee display name", destructive=False, idempotent=True, open_world=False
    ),
    "preview_rule": read("Preview a rule", open_world=False),
    "preview_link_rule": read("Preview a link's rule", open_world=False),
    "propose_rule": write("Propose a rule", destructive=False, idempotent=False, open_world=False),
    # tools_skills.py
    "read_skill": read("Read an agent skill", open_world=False),
    # tools_suggestions.py
    "list_suggestions": read("Suggestions inbox", open_world=False),
    # destructive: an accept merges a transfer pair, splits a row or confirms a match;
    # a reject is durable.
    "decide_suggestion": write(
        "Decide a suggestion", destructive=True, idempotent=False, open_world=False
    ),
    "detect_schedules": write(
        "Detect recurring schedules", destructive=False, idempotent=False, open_world=False
    ),
    # tools_write.py
    "create_transaction": write(
        "Create a transaction", destructive=False, idempotent=False, open_world=False
    ),
    # destructive: a posted row becomes a reversal and a replacement.
    "update_transaction": write(
        "Update a transaction", destructive=True, idempotent=False, open_world=False
    ),
    # destructive: it overwrites or removes the memo already there. idempotent:
    # storage-based; a repeat changes nothing and writes no audit row.
    "set_memo": write(
        "Set a transaction's memo", destructive=True, idempotent=True, open_world=False
    ),
    # idempotent: storage-based; a repeat changes nothing and writes no audit row.
    "mark_cleared": write(
        "Mark a transaction cleared", destructive=False, idempotent=True, open_world=False
    ),
    # destructive: a void takes a row out of the books (a posted one by a correction to
    # zero); a restore corrects the zero row back. idempotent: a repeat is refused
    # (already voided, already restored), and a dry run writes nothing.
    "void_transaction": write(
        "Void or restore a transaction", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: a posted row becomes a reversal and a replacement; backing rows merge.
    "split_transaction": write(
        "Split a transaction", destructive=True, idempotent=False, open_world=False
    ),
    # destructive: the split's lines go (a posted row is reversed and replaced).
    # idempotent: a repeat is refused (no longer a split).
    "unsplit_transaction": write(
        "Remove a split", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: the splits' legs and the rows' categories are re-pointed
    # (posted rows by reversal and replacement). Not idempotent: a repeat is
    # refused (the entries are settled).
    "merge_split_entries": write(
        "Match split entries",
        destructive=True,
        idempotent=False,
        open_world=False,
    ),
    # destructive: the merge's record goes; the rows get their categories back.
    "unmerge": write(
        "Undo a split entry's match", destructive=True, idempotent=True, open_world=False
    ),
    # no ledger change; a repeat is refused (the entries are kept).
    "keep_split_entries": write(
        "Keep split entries", destructive=False, idempotent=True, open_world=False
    ),
    "create_schedule": write(
        "Create a schedule", destructive=False, idempotent=False, open_world=False
    ),
    # destructive: live instances follow the new rule; slots it no longer has drop.
    # idempotent: the same edit again changes nothing more.
    "update_schedule": write(
        "Update a schedule", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: pause drops live instances; end is terminal. idempotent: a repeat
    # is refused or finds the schedule already in that state.
    "end_schedule": write(
        "Pause, resume or end a schedule", destructive=True, idempotent=True, open_world=False
    ),
    "enter_instance": write(
        "Enter a scheduled transaction", destructive=False, idempotent=True, open_world=False
    ),
    # destructive: voids the occurrence. idempotent: a repeat is refused (not live).
    "skip_instance": write(
        "Skip a schedule occurrence", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: replaces the occurrence's amount or date and pins it.
    "override_instance": write(
        "Override a schedule occurrence", destructive=True, idempotent=False, open_world=False
    ),
    # destructive: drops the override (or voids the occurrence).
    "reset_instance": write(
        "Reset a schedule occurrence", destructive=True, idempotent=False, open_world=False
    ),
    # destructive: replaces the payment's figure; recording again replaces it again.
    "record_statement_balance": write(
        "Record a statement balance", destructive=True, idempotent=False, open_world=False
    ),
    # destructive: settles the expected row into the bank row, and can override a
    # rejected proposal. idempotent: a repeat is refused (no longer expected).
    "match": write(
        "Match an expected transaction", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: merges two rows into one transfer.
    "confirm_transfer": write(
        "Confirm a transfer", destructive=True, idempotent=False, open_world=False
    ),
    # destructive: overwrites the name, description, floor or other settings sent.
    # idempotent: the same fields again change nothing.
    "update_account": write(
        "Update an account", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: clears the account's close. idempotent: a repeat is refused
    # (only a closed account reopens).
    "reopen_account": write(
        "Reopen an account", destructive=True, idempotent=True, open_world=False
    ),
    # Not idempotent: a repeat of the same date and figure posts nothing, but
    # it records the reconciliation and emits account.reconciled again
    # (decision 215).
    "reconcile_account": write(
        "Reconcile an account", destructive=False, idempotent=False, open_world=False
    ),
    # destructive: remove=true takes the starting balance out. idempotent: a repeat
    # answers unchanged.
    "set_starting_balance": write(
        "Set a starting balance", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: replace_feed (admin token) moves a feed off an account and brings
    # another bank's rows into it. idempotent: a mapped account is no longer waiting,
    # so a repeat is refused.
    "map_feed_accounts": write(
        "Map bank feed accounts", destructive=True, idempotent=True, open_world=True
    ),
    "disconnect_bank_feed": write(
        "Disconnect this account", destructive=True, idempotent=True, open_world=False
    ),
    # destructive: the import voids pending rows the bank dropped or posted. open_world:
    # fetches from SimpleFIN.
    "trigger_sync": write(
        "Sync the bank feed", destructive=True, idempotent=False, open_world=True
    ),
    # destructive: the import voids pending rows the bank posted. open_world: fetches
    # from SimpleFIN. Not idempotent: ledger rows already there are skipped, but each
    # call archives another fetch and uses one of the day's fetches.
    "refetch_feed": write(
        "Re-fetch from the bank feed", destructive=True, idempotent=False, open_world=True
    ),
}
