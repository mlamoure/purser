---
title: Decide from a chat
description: Let your agent show what needs your attention in a messaging app, one message per item with buttons, using the needs_attention tool's links and ready-made actions.
---

Personal agents often live in a messaging app, where you decide by tapping a
button. The MCP tool `needs_attention` gives an agent everything it needs
for that in one call: what the Dashboard's **Needs attention** card shows,
with a link and the allowed decisions on every item.

## What the tool returns

`needs_attention` answers in three parts, like Purser's other summary tools:

- a one-sentence headline of counts ("4 items need attention: Scheduled
  transactions not seen 1; Possible transfers 1; Transactions that need
  review 2."),
- `structuredContent` with the groups and their items,
- the `attention` widget, for chat apps that show MCP Apps (see below).

The groups come in the Dashboard card's order, with its titles, and only when
they hold something:

| `key` | Title | What is in it |
| --- | --- | --- |
| `late_bills` | Scheduled transactions not seen | expected transactions past their date with no bank transaction yet |
| `match` | Confirm scheduled transactions | a bank transaction the matcher thinks paid a scheduled one |
| `price_change` | Price changes | a fixed bill that now posts at a new amount |
| `transfer_pair` | Possible transfers | two bank transactions that may be one transfer |
| `split` | Split like last time | a new bank transaction to split like the payee's last one |
| `schedule` | Suggested scheduled transactions | a recurring pattern to add to your forecast |
| `transfer_link` | Transfer rules | a rule to link transfers like one you confirmed |
| `trade_rule` | Securities trade rules | a rule to mark brokerage rows like one you marked |
| `auto_confirmed` | Confirmed automatically | what schedules confirmed on their own in the last 7 days (nothing to decide) |
| `review` | Transactions that need review | bank transactions with no category and unaccepted reconciliation adjustments |

Each group carries its exact `count`, its first items (`limit`, 1 to 10,
default 3) and `more`: the existing call that lists the rest, such as
`list_suggestions` with `kind`, `sort: "oldest"` and `offset`. `total`
counts what waits for a decision. The answer is kept to a fixed size: when
many groups are busy, every group gets its first item before any gets a
second, `truncated` is `true` and the counts stay exact. Pass `kind` to read
one group, or `account` (an id or path) for one account.

## One message per item

Every item has a `url` and `actions`:

```json
{
  "id": "0b8e4a52-6f1d-4c3e-9a71-2d5f8c1e7b40",
  "headline": "Example Streaming: monthly -15.99 on Checking",
  "url": "https://purser.example.com/?attention=schedule&card=0b8e4a52-6f1d-4c3e-9a71-2d5f8c1e7b40",
  "actions": [
    {
      "label": "Create scheduled transaction",
      "tool": "decide_suggestion",
      "arguments": {
        "suggestion_id": "0b8e4a52-6f1d-4c3e-9a71-2d5f8c1e7b40",
        "decision": "accept"
      }
    },
    {
      "label": "Snooze 30d",
      "tool": "decide_suggestion",
      "arguments": {
        "suggestion_id": "0b8e4a52-6f1d-4c3e-9a71-2d5f8c1e7b40",
        "decision": "snooze"
      }
    }
  ]
}
```

- Use each action's `label` as the button text. Labels are fixed words (the
  same as the admin UI's buttons) and never contain a payee, a description or
  an amount.
- When the person taps a button, call `tool` with `arguments` exactly as
  given. The call goes through the usual tool, so it needs a token with write
  scope and lands in the audit log like any other decision.
- An action with `needs` wants one more value before the call: `category` (a
  category path, for a transaction with no category) or `posted_id` (the id
  of the bank transaction that paid a late bill). Ask the person, add the
  value to `arguments` and call.
- Offer the `url` as "Open in Purser". It opens the admin UI on that item:
  the Dashboard with the group expanded and the card in view, or the
  account's register filtered to the transactions that need review. It
  carries ids only.

Some decisions have no button because no MCP tool makes them, or because they
need more than a tap: editing a suggestion's draft before accepting it,
activating a draft rule, undoing a match decision, sending an automatic
confirm back to review. The `url` covers those. A suggestion kind newer than
the tool's list of decisions shows its headline and `url` with no buttons.

## In a chat app that shows MCP Apps

Hosts that support MCP Apps draw the answer as the **Needs attention**
widget: the same groups and cards, with one button per action. A click calls
that action's tool through the host, exactly as an agent would, so the
person's token, the audit log and disclosure are unchanged; four decisions
take four clicks and no model turns.

- **Set category** opens a category picker (from `list_categories`) on the
  card; the other value an action can need, the bank transaction that paid a
  late bill, is chosen in Purser, so **Mark paid** opens the item there.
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
[Connect an agent](../../how-to/connect-an-agent/) for tokens and scopes and
[Suggestions inbox](../../how-to/suggestions/) for what each decision does.
