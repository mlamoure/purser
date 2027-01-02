---
title: Decide from a chat
description: Let your agent show what needs your attention in a messaging app, one message per item with buttons, using the needs_attention tool's types, counts, links and ready-made actions.
---

Personal agents often live in a messaging app, where you decide by tapping a
button. The MCP tool `needs_attention` gives an agent everything it needs
for that in one call: what the web app's **Needs attention** page shows, with
a link and the allowed decisions on every item. What each type means for the
person is in
[What needs your attention](../../how-to/suggestions/#what-needs-your-attention).

## What the tool returns

`needs_attention` answers in three parts, like Purser's other summary tools:

- a one-sentence headline of counts, what counts first ("7 items need
  attention (3 problems, 4 to decide): Late bills 2; Reconciliation
  adjustments 1; Confirm matches 2; Possible transfers 1; Uncategorized
  transactions 1. Recommendations: Recommended scheduled transactions 1;
  Category rules 3."),
- `structuredContent` with the levels, the types and their items,
- the `attention` widget, for chat apps that show MCP Apps (see below).

## Types and levels

Every item belongs to one **type**: the heading the person reads. Each type
has a **level**, which sets its order, how the web app colours it and whether
it counts:

| Level | Title | Counts toward `total` |
| --- | --- | --- |
| `problem` | Problems | yes: something may be wrong |
| `decide` | To decide | yes: a decision only the person can make |
| `recommended` | Recommendations | no: optional, nothing goes wrong if it waits |
| `done` | Done for you | no: already done, nothing to decide |

The types come in this order, the same as on the Needs attention page, and
only when they hold something (`groups` in the answer):

| `key` | Title | Level | What is in it |
| --- | --- | --- | --- |
| `late_bills` | Late bills | `problem` | planned payments, deposits and transfers past their date with nothing recorded for them yet (and no bank transaction proposed for them) |
| `unmatched_entries` | Unmatched entries | `problem` | entries recorded after the fact, and scheduled transactions entered on their due date on an account a bank feeds, that no bank transaction has matched, past their wait (7 days by default). Only where a bank feed can send the transaction |
| `late_transfers` | Late transfers | `problem` | recorded transfer sides still waiting on the affected account's reminder date |
| `reconciliation_adjustments` | Reconciliation adjustments | `problem` | differences a reconcile posted that nobody has explained or accepted |
| `sign_changes` | Bank sign changes | `problem` | suggestion kind `sign_change`: a bank re-sent transactions Purser already had with the opposite sign, so new ones on that account may be landing backwards. One action, **Acknowledge**; the item carries `pairs` (each date with the sign before and now), `rows`, `skipped`, `advice` and `settings_url` |
| `bank_connections` | Bank connections | `problem` | a bank login that needs the person: for SimpleFIN, they sign in again at SimpleFIN Bridge; code `con.access` (with `institution` null) means the Bridge refused Purser's own access, which they renew there. Each item carries `institution`, `provider`, the issue's `code` and a `url` to the Needs attention page; no tool signs in for them |
| `rules_to_closed_accounts` | Rules to closed accounts | `problem` | an active rule whose target account is closed, so it files nothing. Each item carries the rule's condition (`rule`), the `account` and a `message` to show; no actions: the person reopens the account or changes the rule |
| `payment_variations` | Confirm matches | `decide` | suggestion kind `match` (a bank transaction the matcher thinks paid a scheduled one; `draft.reason` `price_changed` when only its amount differs) |
| `possible_transfers` | Possible transfers | `decide` | suggestion kinds `transfer_pair` (two bank transactions that may be one transfer) and `split_backing` (a bank transaction, or one day's bank transactions from one sync, that may match a split entry: an account line of a split still waiting for that account's bank transaction; accepting matches them) |
| `split_entries` | Split entries to match | `decide` | one item per account whose bank transactions support a match of several split entries. Its `combinations` (the first three; `combination_count` when there are more) each hold the evidence for one match: the unconfirmed bank transaction (`row`), the two or more waiting `entries` dated so it is inside their window (each with `days_from_row`) that sum exactly to it, their `total`, the `difference` (0) and `same_payee`. One action, **Match** (`merge_split_entries`), which needs the `entries` and the bank transaction's id of the combination the person chooses. Purser never matches one by itself |
| `uncategorized` | Uncategorized transactions | `decide` | bank transactions with no category |
| `recommended_schedules` | Recommended scheduled transactions | `recommended` | suggestion kind `schedule`: a recurring pattern Purser found, or a schedule an agent proposed |
| `schedule_changes` | Proposed schedule changes | `recommended` | suggestion kind `schedule_update`: changes to an existing schedule offered by an agent |
| `category_rules` | Category rules | `recommended` | suggestion kinds `split` (a new bank transaction to split like the payee's last one), then `trade_rule` (a rule to mark brokerage rows like one you marked) |
| `uncategorized_other` | Other uncategorized transactions | `recommended` | transactions with no category that need no review, such as imported history: `count` 1, and one item with `rows`, `oldest_date`, `newest_date` and `q` (the `search_transactions` query that lists them); actions **Snooze 30d** and **Don't show this again** (`dismiss_recommendation`) |
| `stale_prices` | Stale prices | `recommended` | one item per brokerage account with holdings valued at a price older than `price_stale_days` (7 days by default): `account`, and `holdings` (the first five, each `symbol`, `price_as_of` and `value` at that price; `holding_count` when there are more); `url` opens the account's holdings. One action, **Record price** (`record_price`), which needs the `date` and `close` (and the `symbol` when the item names several): ask the person for the price |
| `confirmed_automatically` | Confirmed automatically | `done` | the scheduled transactions matched on their own at another amount than the scheduled one (each with its `variance`), and the bank transactions matched on their own to a split entry (`kind` `split_backing`), in the last 7 days |

A suggestion kind newer than this table is a type of its own: its `key` is
the kind, its title the kind in words, its level `decide` (so it counts), and
it comes after the other `decide` types. Its items have a headline and a
`url` and no buttons.

Every group has `key`, `title` and `help` (one line saying what the type
holds; show both as written), `level`, `count`, `counted`, `url` (the Needs
attention page with that type selected) and its first `items`.

## What counts

`total` is the number of items that need the person: every `problem` and
`decide` item. It is the same number the web app shows on its **Needs
attention** link and in the Overview card's header. `levels` lists each level
that has something in it, with its `title`, a `help` line saying what the
level means for the person, its `count` and `counted`. A `recommended` or
`done` group has its own `count` and a `counted` of 0: it never adds to
`total`. When you report, lead with what counts and offer recommendations as
optional.

**Uncategorized transactions** have two numbers. `count` is every bank
transaction with no category; `counted` is the ones whose transaction date is
within the last `days` days (90 unless the person changed the look-back
window; see
[What the number counts](../../how-to/suggestions/#what-the-number-counts)).
Only `counted` adds to `total`. The tool can page through all flagged rows.
The web page lists recent rows and links to older ones in Transactions.
When some are older, the headline says both: "Uncategorized
transactions 1 in the last 90 days (4 in all)". When nothing counts, the
headline begins "Nothing counted needs a decision:" if a problem or decision
type still lists something (older uncategorized transactions), and "All
clear: nothing needs a decision." if none does; either way, the
recommendations and what was confirmed automatically can follow it.

## Reading one type, one account, more items

Pass `kind` (a type key from the table, or a newer kind's own key) to read
one type, and `account` (an id or path) to narrow every type to one account.
An older group key that became exactly one type is read as that type: `match`
answers as `payment_variations`. `review` became two types and is refused
with their keys (`uncategorized`, `reconciliation_adjustments`); pass one.
Any other key that names no type is refused with the list of type keys. With `kind`,
only `groups` narrows: `total` and `levels` stay those of the whole picture.
The headline names the type first, with its level and counts, then the whole
picture, labelled as such: "Uncategorized transactions (to decide): 4, 1 of
them in the last 90 days. Everything together: 7 items need attention (3
problems, 4 to decide)." A type that never counts says so: "Category rules
(recommendations, not counted): 3. Everything together: …".

Each group lists its first items (`limit`, 1 to 10, default 3). The answer is
kept to 18,700 characters of compact JSON. When a long answer would go past
that, every type gets its first item before any gets a second, `truncated`
is `true`, and the counts stay exact. With every type busy at once, the last
one, Confirmed automatically, may list nothing.
When a group has more than it lists, `more` is the existing call that lists
the rest, `{tool, arguments}`:

- **A type of several suggestion kinds** (Possible transfers, Category rules)
  lists its kinds in order, each oldest first, and every item names its
  `kind`. `kinds` gives each kind's count in that order. `more` is
  `list_suggestions` for the first kind with items left, with `sort:
  "oldest"` and `offset` set past the ones already listed. Page on with
  `offset` until that kind is done, then call `list_suggestions` for each
  later kind in `kinds` from `offset: 0`. A type of one kind works the same
  way.
- **Late bills** and **Unmatched entries**: `more` is `list_unmatched` with
  `direction: "expected"`; keep the rows whose `attention` is `late_bill` or
  `unmatched_entry`. A row past its date is not always listed: a purchase
  entered by hand after the fact, or a scheduled transaction entered on its
  due date, waits for its bank transaction first (7 days by default). A proposed
  bank match appears under **Confirm matches**. A row the person asked
  to see again tomorrow carries `remind_on` instead.
- **Late transfers**: the item opens its transaction. It names the account,
  transfer amount, direction and due date. Actions find the bank transaction
  when applicable, mark the side cleared, or change the reminder setting.
- **Uncategorized transactions** and **Reconciliation adjustments**: `more`
  is `review_batch` with the type's `reason` (`uncategorized` or
  `reconciliation_adjustment`) and `offset` set past the rows already listed,
  such as `{"tool": "review_batch", "arguments": {"limit": 25, "reason":
  "uncategorized", "offset": 3}}`. Call it, add the rows it returns to
  `offset`, and call again until its `remaining` is 0. Both types also carry
  `accounts`: the first three accounts with their count and a link to the
  account's register filtered to the rows that need review, and
  `account_count` when there are more.
- **Split entries to match** lists accounts, not rows: an item's `url` opens
  the account's combinations, and `combination_count` says how many there
  are when the item lists only the first three.
- **Confirmed automatically** lists what was confirmed (a schedule's with its
  `variance`) and has nothing to decide.

An abridged answer with `limit: 1` (two of its eight types shown):

```json
{
  "total": 8,
  "levels": [
    {"key": "problem", "title": "Problems", "help": "Something may be wrong. Check these first.", "count": 3, "counted": 3},
    {"key": "decide", "title": "To decide", "help": "Waiting for your decision. These count toward the total.", "count": 5, "counted": 5},
    {"key": "recommended", "title": "Recommendations", "help": "Optional. Things Purser could do for you from now on.", "count": 4, "counted": 0}
  ],
  "groups": [
    {
      "key": "payment_variations",
      "title": "Confirm matches",
      "help": "Compare bank transactions with their planned payments before confirming.",
      "level": "decide",
      "count": 2,
      "counted": 2,
      "url": "https://purser.example.com/needs-attention?type=payment_variations",
      "items": [
        {
          "id": "56fc1712-7717-4a65-89c4-9d8606c189ff",
          "kind": "match",
          "headline": "City Utilities: -95.00 on 2026-11-26 against -180.00 scheduled 2026-11-23 on Checking — 85.00 less than scheduled",
          "url": "https://purser.example.com/needs-attention?type=payment_variations&card=56fc1712-7717-4a65-89c4-9d8606c189ff",
          "actions": [
            {"label": "Confirm match", "tool": "decide_suggestion", "arguments": {"suggestion_id": "56fc1712-7717-4a65-89c4-9d8606c189ff", "decision": "accept"}},
            {"label": "Not this one", "tool": "decide_suggestion", "arguments": {"suggestion_id": "56fc1712-7717-4a65-89c4-9d8606c189ff", "decision": "reject"}}
          ]
        }
      ],
      "kinds": {"match": 2},
      "more": {"tool": "list_suggestions", "arguments": {"kind": "match", "sort": "oldest", "offset": 1}}
    },
    {
      "key": "uncategorized",
      "title": "Uncategorized transactions",
      "help": "Bank transactions with no category. Find older ones in Transactions.",
      "level": "decide",
      "count": 1,
      "counted": 1,
      "url": "https://purser.example.com/needs-attention?type=uncategorized",
      "items": [
        {
          "id": "d5b9a830-065b-4228-8f8b-33943c2fba49",
          "reason": "uncategorized",
          "account": "Example Card",
          "date": "2026-11-27",
          "payee": "Example Market",
          "description": "EXAMPLE MARKET 0042",
          "amount": "-33.0000",
          "category": "expenses.uncategorized",
          "url": "https://purser.example.com/?attention=review&account=d6155f39-cc1a-4f83-aed8-bf7e4a22d13e&transaction=d5b9a830-065b-4228-8f8b-33943c2fba49",
          "actions": [
            {"label": "Set category", "tool": "update_transaction", "arguments": {"transaction_id": "d5b9a830-065b-4228-8f8b-33943c2fba49"}, "needs": ["category"]}
          ]
        }
      ],
      "days": 90,
      "accounts": [
        {"id": "d6155f39-cc1a-4f83-aed8-bf7e4a22d13e", "name": "Example Card", "count": 1, "url": "https://purser.example.com/?attention=review&account=d6155f39-cc1a-4f83-aed8-bf7e4a22d13e"}
      ]
    }
  ],
  "truncated": false
}
```

## One message per item

Every item has a `url` and `actions`, as above.

- Use each action's `label` as the button text. Labels are fixed words (the
  same as the Purser UI's buttons) and never contain a payee, a description or
  an amount.
- When the person taps a button, call `tool` with `arguments` exactly as
  given. The call goes through the usual tool, so it needs a token with write
  scope and lands in the audit log like any other decision.
- An action with `needs` wants one more value before the call: `category` (a
  category path, for a transaction with no category), `posted_id` (the id
  of the bank transaction that paid a late bill: `payment_candidates` lists
  the ones to choose from, best first, and its `wider_days` searches more
  dates; show the person payee, date and amount beside the bill's before
  calling `match`), `amount` and `date` (what was actually paid, for **Mark
  paid** on an account with no bank feed), `date` (**Change expected
  date**) or `date` and `close` (**Record price**, with `symbol` when the item
  names several). Ask the person, add the value to `arguments` and call. A late
  bill closed since the list was read (a sync matched it, the person acted
  in Purser) is refused, saying what happened to it: read the list again. **Match** on a split entries item needs
  two, both read from the combination the person chooses: `entries` (each
  entry's `transaction_id` and `line`) and `row_ids` (the `row`'s
  `transaction_id`). Show the combination's evidence first, and call
  `merge_split_entries` with `dry_run: true` to preview it.
- Offer the `url` as "Open in Purser". It opens Purser on that item:
  the Needs attention page on the type’s tab with the line open, or
  the account's register filtered to the transactions that need review. It
  carries ids only. Links an older Purser sent
  (`/?attention=<group>&card=<id>`) still open the type that now holds the
  item.

A whole Recommendations type of cards, `recommended_schedules` or
`category_rules`, can be dismissed at once when the person wants none of it:
`dismiss_recommendation` with that `kind`, `decision` `reject` and
`confirm_count`, the group's `count` you read (with the same `account`, if
you narrowed to one). It rejects every open card of the type that is not
snoozed, exactly and for good, as `decide_suggestion` rejects one: nothing
suggests them again and there is no undo. Tell the person the count and that
it is for good, and call it only when they agree. A count that differs from
the current one changes nothing, and the error gives the current one: read
the type again and ask. No other type is dismissed this way.

Some decisions have no button because no MCP tool makes them, or because they
need more than a tap: editing a suggestion's draft before accepting it,
activating a draft rule, undoing a match decision, sending an automatic
confirm back to review. The `url` covers those. A suggestion kind newer than
the tool's list of decisions shows its headline and `url` with no buttons.

## In a chat app that shows MCP Apps

Hosts that support MCP Apps draw the answer as the **Needs attention**
widget: the same types in the same order, with their counts and cards, and
one button per action. A click calls
that action's tool through the host, exactly as an agent would, so the
person's token, the audit log and disclosure are unchanged; four decisions
take four clicks and no model turns.

- **Set category** opens a category picker (from `list_categories`) on the
  card; the other values an action can need (the bank transaction that paid
  a late bill, the amount and date actually paid, a new expected date) are
  chosen in Purser, so **Find payment**, **Mark paid** and **Change expected
  date** open the item there. **Skip this payment**, **Cancel planned
  payment** and **Remind me tomorrow** act on the card.
- A **Split entries to match** card is named by its account and shows each
  combination's evidence: the bank transaction, the entries that add up to it with
  how many days each is dated from the row, their total, the difference and
  "same payee". Each combination has its own **Match**, which calls
  `merge_split_entries` with that combination's entries and bank transaction. There is no
  Keep in the widget: an entry no bank transaction fits is kept in the account's
  register.
- A decided card stays in place, marked with what was decided. Only a
  category set in the widget offers **Undo** (it puts the row's category
  back); everything else is changed in Purser.
- **Open in Purser** on every card opens its `url`; **Full screen** appears
  when the host offers it.
- After each decision the widget tells the model which items were decided,
  by id and button label only: never a payee, a description or an amount.
- A host without MCP Apps shows the headline and the structured answer, as
  above.

## Keeping details out of the conversation

`needs_attention` takes `withhold` like the other read tools: with
`["payee", "description", "amount"]` payees become references, and
descriptions and single amounts are left out, while the counts, the labels,
the actions and the links stay exactly the same. Tapping a button still works,
and the person sees the details through the `url`.

The widget draws the withheld details for the person itself: it reads them
with `attention_details`, a tool marked for the widget only
(`_meta.ui.visibility: ["app"]`). A host that implements MCP Apps tool
visibility neither lists that tool to the model nor lets the model call it,
so the details reach the screen and not the conversation. **A host without
that support lists `attention_details` to the model like any other tool**,
and an agent that calls it reads the details it asked to withhold. It is an
ordinary read-scope tool, recorded in the audit log like every read: it
gives nothing a read token cannot already read with `needs_attention`
without `withhold`. Withholding is the agent's choice for what enters the
conversation, not a barrier between the token and the data. See
[what a token allows](../../explanation/agents-and-purser/#tokens-and-what-they-allow) and
[Suggestions inbox](../../how-to/suggestions/) for what each decision does.
