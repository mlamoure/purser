"""llms.txt / tool-guide generation — same source as the describe tool."""

from purser.config import get_settings
from purser.mcp.server import mcp
from purser.mcp.tools_skills import skill_index

CONVENTIONS = """\
## Conventions

- Amounts are decimal strings; negative = money out of the account.
- Transaction lifecycle: expected -> pending -> posted. An expected or pending
  row that is skipped, voided or taken over by its bank transaction becomes void, and
  so does a row joined into a transfer. Posted rows are immutable: a
  correction, or voiding one, adds a linked reversal+replacement pair and the
  original stays posted.
- Manual transactions and scheduled bills and income on one account count
  as pending from their date. When a bank transaction matches, it takes over from
  the pending transaction. An exact amount match applies a manual transaction's
  split to the bank transaction, and a match at a different amount keeps the bank transaction's
  category.
- A bank transaction that should not count at all (the bank delivered one charge
  twice, or lists a row only for information) is voided:
  void_transaction(transaction_id), with a note if it helps. A posted row is
  corrected to zero and no sync brings it back; restore=true undoes it. A
  real row in the wrong category is recategorized instead, and a balance gap
  with no wrong row is a reconciliation, never a void.
- Writes take the write scope, and you act with the user's authority:
  write directly when carrying out the user's request. When acting on your
  own initiative (a pattern you noticed, a rule you think would help),
  propose instead: leave activate false on propose_rule (a draft rule never
  runs), pass propose=true to create_schedule (a suggestion card), or leave
  it to the suggestions inbox. Every write is attributed to your token in
  the audit log and is reversible.
- The person may have chosen, in Settings ("Ask me before"), to be asked
  before dispose_asset, a reconcile_account that posts an adjustment,
  set_starting_balance, or a save_budget that replaces the active budget, and
  which account they meant when an account name matches several. Purser asks
  through MCP elicitation, which your app answers with the person, not you.
  A declined write returns {"declined": true, "answer": ..., "message": ...}
  with nothing written: tell the person, do not retry it. dry_run never asks.
  A runtime with nobody at the keyboard should not declare elicitation.
- Privacy is your choice, per call. What you read into the conversation may
  reach your model provider, so when the question or action does not need
  payee names, descriptions or single amounts (a count, a category, which
  account, a total, a pattern to act on), pass withhold=["payee",
  "description", "amount"] or any subset. Payees then arrive as stable
  references like py_8k2mq4x7ra, and the response names what it withheld in
  `withheld`. Nothing is withheld unless you ask, so a question about who or
  how much simply reads the data. Filter and act with payee references and
  transaction ids; a payee name the user typed may be used as a filter. To
  show the user details, call present(transaction_ids) and reply with its
  link instead of repeating them. Aggregates (totals, balances, net worth)
  are always exact. The REST API takes the same withhold query parameter.
- Schedules are the durable rules behind the forecast. Their planned rows
  can be entered (enter_instance), overridden, reset, skipped or marked
  paid. By default they enter the pending ledger on their due dates. Use
  update_transaction or void_transaction after entry. Renaming a schedule
  relabels its planned rows.
  amount_from says how much a schedule plans and estimate_from where its
  estimated payments come from; preview_schedule_payments shows the payments
  a choice would plan. A payment to a card takes its amount from the card; a
  card statement (email or notice) goes to
  record_statement_balance(statement_balance, account, due_date), which
  sets that payment to the statement balance (basis 'statement' in
  forecast_balance). A row the matcher proposed a bank transaction for shows
  proposed_posted_id in list_unmatched; the proposal is also a kind='match'
  suggestion (decide_suggestion accepts or rejects it — a rejection is
  remembered), and match(expected_id, proposed_posted_id) confirms it too. A
  recurring
  transfer (card payment, contribution) names a counterparty_account instead
  of a category. Purser proposes schedules it detects as SUGGESTIONS —
  list_suggestions / decide_suggestion — and nothing activates without a
  decision; run detect_schedules to scan history now.
- The schedule says whether a payment's amount is an estimate (amount_estimated),
  until someone sets or confirms that payment's own. Set one payment's amount
  only when it is known: a bill, a statement, the user's word. For a guess,
  change how the schedule estimates it. Read evidence, original estimates and
  actual variance with get_schedule_occurrence(id).
  update_occurrence_certainty changes only the dimensions supplied for that one
  occurrence: state, source, as_of, note, optional value. History cannot confirm
  an obligation; a statement confirms only what it establishes. Confirmation
  never posts cash or confirms future cycles. A certain match is automatic
  unless the household chose Recommend in Settings (then every match waits
  as a card). A match waits for review when it is ambiguous, or when the
  amount is one the schedule's amount_match does not cover
  (update_schedule: exact, within an amount or percent, any; set it only when
  the user asks): a fixed bill at a new price (review_reason price_changed)
  or an estimate outside within. A manual transaction automatically matches
  only a bank transaction of exactly its amount on its account,
  dated within the household's entry match window, whatever the payee; when
  two bank transactions or two entries fit, it waits as an ambiguous card. Unmatch
  preserves evidence; reset returns to the rule while retaining the original
  and history.
- A brokerage account takes its holdings from the feed or, once its
  holdings_source is manual (set at creation, or by an admin later), from
  positions entered in Purser:
  record_position(account, symbol, quantity, as_of) is "I hold N shares as
  of D" (backdating re-values history from D), record_price(symbol, date,
  close) supplies a close, and a daily provider fetch may supply the rest.
  A close resolves newest date first; a manual close only wins a same-date
  tie. list_holdings shows each account's source, value, and the positions
  with no price (adding nothing to net worth) or a stale close. A feed
  position the feed values at 0 (a plan-only fund no provider prices) is
  valued from a close recorded with record_price; until one exists it has
  no price.
  record_sale(account, symbol, quantity, price, trade_date) records a sale:
  its net proceeds land on the account's cash (against equity.securities,
  never income) unless proceeds_to='none'. A cash_already_recorded refusal
  means the account already shows a row of that amount: call again with
  transaction_id set to that row's id to link it as the sale's cash, or with
  force_cash=true when that row is a different payment. dry_run=true answers
  without writing. reverse_position_event(event_id) undoes a wrong sale (its
  shares and cash; reopen_position(position_id) first when its position is
  closed); a trade's cash row (a securities trade a recorded trade holds)
  is corrected only that way. record_buy(account, symbol, quantity, price,
  trade_date) records a purchase, with funded_from='cash' when its cost left
  the account's cash; on a position whose lots were captured, pass lot (the
  captured lot's id or reference) so the purchase links that lot: unlinked,
  it is refused when a later complete capture already counts its shares,
  and otherwise opens a second lot and adds them again.
  record_split(account, symbol, ratio,
  effective_date) records a stock split ('2:1' forward, '1:10' reverse):
  every share becomes that many, each lot keeping its basis and term;
  cash_in_lieu is what the broker paid for the fractional share. Reversing
  the split restores everything, its cash in lieu included.
  record_position_events(account, symbol, events) records up to 500 events
  of one holding all or nothing (each what POST /positions/{id}/events
  takes; a vest of an award adds award), checked as a whole: dry run first,
  then dry_run=false with expect_hash=plan_hash.
- On a brokerage account whose holdings come from the feed, a buy or sell
  row is a securities trade: update_transaction(securities_trade=true) marks
  it (never category=equity.securities) and proposes a trade_rule card; a
  category changes it back. Purser never guesses which rows are trades.
  A "Balance adjustment" row is Purser's post-sync true-up of such an
  account's cash; leave it as it is.
- A bank account the feed delivers is not in Purser until it is mapped;
  feed_status lists the waiting ones as not_connected. map_feed_accounts()
  answers Purser's plan for them (name, type, path, and why that type) and
  writes nothing; show it to the person, then
  map_feed_accounts(accounts=[{"ref": ...}, ...]) applies the lines they
  agreed to, overriding what they corrected. The type can change afterwards
  only among checking, savings and cash, so never apply a plan the person
  has not seen.
- A bank feed brings about three months of rows and no balance from before
  them. Mapping a new account therefore posts a "Starting balance" row
  against equity.opening_balances, and Purser lowers it by itself when older
  history is imported.
  Use set_starting_balance(account) to set or verify it and read the
  operation's status. The account_balance comparison is for today and may
  differ from setup. Use the starting-balance operation for that figure.
- A transaction needs review only for a reason: a bank transaction with no
  category (categorize it; propose_rule when the payee recurs), or a
  reconciliation adjustment (recategorize or split it to what it was, or
  accept_reconciliation_adjustment when it is right as it is). describe
  counts them; review_batch lists them with their reason. Rows you or the
  user enter, QIF/CSV imports and Purser's own entries never need review.
- When the person has set up an AI provider (Settings -> Categories -> AI
  categorization), Purser's own pass sends it uncategorized rows that no
  rule or earlier choice covers: at most a daily limit of rows, newest
  first, each row once per model. recategorize_with_ai(transaction_ids)
  asks that model about rows the person chooses, categorized or not; each
  row sent counts toward the same daily limit, and dry_run=true shows its
  answers, changes nothing and still counts. A transfer answer leaves the
  row as it is for Purser's transfer matching. Use it when the person wants
  the model's answer. When you know the category, update_transaction sets
  it directly, and categorize_transactions sets it on up to 500 rows in
  one call.
- forecast_balance carries `coverage`: schedules_active == 0 means the line
  is flat by construction, not a quiet month.
- A purser:// URI a tool hands out (daily_uri, series_uri, status_uri,
  history_uri, table_uri) is the full
  series: resources/read, or read_series(uri) where a gateway forwards only
  tools. Both are exempt from the response budget — read one only when the
  compact answer is not enough.
- Accounts and categories accept a UUID or an ltree path (e.g.
  expenses.dining.coffee). Categories are virtual accounts.
- update_account renames a real account. Only the display
  name changes; the path never does, so tools, rules and outside
  integrations that refer to the account keep working. The name is also a
  transfer signal in bank text. Categories are renamed in the app.
  update_account(min_balance="500.00") sets a checking, savings or cash
  minimum. update_account(credit_limit="10000.00") sets a card's positive
  limit in its currency. Purser emits forecast.shortfall when the next
  30 days project below the minimum or over the limit. An empty string
  clears the threshold.
- A closed account (closed=true in list_accounts) takes no new transactions,
  and a write that needs it open is refused. When the person wants the change
  made, reopen_account(account) opens it again; tell them, since closing it
  again is done in the app (dispose_asset closes only a hand-valued asset
  that is sold or written off). Editing a posted transaction on it with
  update_transaction needs no reopening.
- Transfers are ONE transaction with two real-account postings. A split loan
  payment (confirm_transfer with remainder_category) keeps both bank legs
  exact and adds one interest/fee category posting for the difference. A
  confirm_transfer answer says repeats=true, with the drafted transfer_link
  rule as a sentence, when the person has linked this pattern before: ask
  whether to link it automatically from now on, then link with
  create_rule=true (preview_link_rule asks before the link). Two recent bank
  transactions that look like one transfer but carry no signal are a
  kind='transfer_pair' suggestion: accepting it confirms the transfer, and
  rejecting it means nothing ever links that pair automatically.
- Splits (Quicken style): split_transaction spreads one bank transaction over
  category lines and [account] lines that add up to the row's amount (a
  paycheck: gross, taxes, [401k]). An [account] line is a split entry: it
  counts on that account at once, until the account's own bank transaction matches
  it; then that is the record there, on the bank's date. One exact bank
  transaction for one entry is matched by Purser itself when certain (whats_new
  splits_backed), else a kind='split_backing' suggestion asks. One for SEVERAL
  entries (a paycheck and a bonus check paid the same day) is never
  matched by Purser: needs_attention lists the combinations the evidence
  supports (split_entries: a bank transaction and the entries dated within its window
  that sum exactly to it) and
  merge_split_entries(entries, row_ids, dry_run=true first) matches one
  when the person agrees; unmerge undoes any such match. keep_split_entries only
  when the person says the account's feed will never send one. A split
  is never a transfer; a kind='split' suggestion offers the payee's last
  split for a new row, never automatically.
- Budgets are tracking targets on existing categories (never envelopes:
  nothing is assigned or moved). Build one with the user from
  suggest_budget (facts per category from complete months, and Purser's
  suggested period and amount; you interpret them), then save_budget(name,
  lines=[{category, amount, period}]). Targets are positive: spending for
  expense categories, money received for income ones. A new budget is a
  scenario until activated: pass activate=true only when the user wants to
  track it; at most one budget is active, and activating one leaves the
  previous one as a scenario. Lines given when creating start with the
  budget; a later edit applies from the current month (effective_from
  dates it otherwise), so past months keep their targets. budget_status
  reports the active budget (or any, by id or name) for a month, a year
  (yearly lines are judged on the year to date) or a prorated range, with
  totals that add up the rows, scheduled bills still to come and a state
  per line (income: above_plan, never over). A line counts actuals only on
  days it has a target (covered_from says since when); a yearly line under
  a monthly one is carved out and judged on its own. list_budgets compares
  scenarios at headline level. Deleting a budget is REST only.
- Aggregate questions (spending, net worth, balance history, forecasts,
  budgets, unmatched) each have a dedicated tool — never page transactions to compute
  totals or balances yourself.
- Balance over time: ONE account = balance_history(account, period); the whole
  portfolio = net_worth(period); forward-looking = forecast_balance(account,
  days). A running balance is recorded per row, never derived by summing.
- A tag is a label for what no category says (a trip, a property, what is to
  be reimbursed). A transaction has one category and any number of tags; a
  split line can have its own. Rows carry them as `tags` (and a split
  `line_tags`, those only its lines have), only when there are any. What a
  tag adds up to is spending_summary(tag=...), and the tags side by side
  group_by='tag': never sum the rows search_transactions(tag=...) lists.
  set_tags puts tags on up to 500 transactions or takes them off. To tag
  what is still to come, give tags to the schedule (update_schedule) or to a
  rename rule (propose_rule). A name no tag has is refused with the nearest
  ones; only create_tag makes one.
- spending_summary totals are positive-for-spend (category-leg convention);
  search_transactions amounts are negative-for-spend.
"""


async def build_llms_txt() -> str:
    lines = [
        "# Purser — the privately hosted finance back-end for your personal AI agent",
        "",
        "Purser stores financial records and performs calculations for your agent.",
        "Day-to-day work uses MCP or REST; the Purser UI covers setup, access and records.",
        "Connect to /mcp",
        "with a Bearer API token. The person chooses its scopes: a read token sees their",
        "finances and answers requests from the Purser app; a read + write token also",
        "makes changes.",
        "",
        CONVENTIONS,
        "## Skills",
        "",
        "Step-by-step how-tos for particular jobs. Load one only when a task needs",
        "it: read_skill(name), or resources/read of skill://<name>/SKILL.md (MCP",
        "clients with the Skills extension list them with skills/list).",
        "",
        *(f"- **{s['name']}**: {s['description']}" for s in skill_index()),
        "",
        "## Tools",
        "",
    ]
    from fastmcp.apps.config import is_model_visible

    for tool in await mcp.list_tools():
        if not is_model_visible(tool):
            continue  # a widget's own tool (_meta.ui.visibility ["app"]), not the agent's
        description = (tool.description or "").strip().replace("\n", " ")
        lines.append(f"- **{tool.name}**: {description}")
    lines += [
        "",
        "## First call",
        "",
        "Call `describe` in a fresh session — it returns the data model,",
        "conventions, your token's scopes, the category tree, and the account",
        "list in one compact round-trip.",
        "",
        "## Source code",
        "",
        "Purser is licensed under PolyForm-Noncommercial-1.0.0. This",
        f"instance's source code: {get_settings().source_url} (also GET /source).",
        "",
    ]
    return "\n".join(lines)
