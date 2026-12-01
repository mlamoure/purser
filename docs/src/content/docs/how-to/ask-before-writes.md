---
title: Ask before an agent writes
description: Have Purser ask you, in your agent's app, before it closes an asset, posts a reconciliation adjustment, changes a starting balance or replaces the active budget.
---

Your agent acts with your authority: when you ask it to reconcile an account or
close the sale of a house, it does, and every write is in the audit log and can
be reversed. If you would rather see the figure and say yes yourself before a
few of those writes, turn on **Ask me before**. Purser then pauses the agent's
call, shows you a question in the agent's app, and carries on only when you
agree.

**Ask me before** is a courtesy confirmation for a well-behaved agent, not a
security boundary. Purser cannot tell who answered the question: the answer is
whatever the agent's app reports. A compromised agent runtime, or a script
that holds the agent's token, can answer yes on your behalf, and the same
writes are open to a `write` token over the REST API without any question.
To limit what an agent can do at all, give it a `read` token, and revoke a
token you no longer trust.

## Turn it on

1. Sign in to Purser as an administrator and open **Settings -> Agents & API
   -> Ask me before**, the last tab.
2. Under **Ask me before**, choose:
   - **Off** (the default): Purser never asks; agents work as they always
     have.
   - **Ask when the agent's app can**: Purser asks whenever the agent's app
     can show a question. An app that cannot goes ahead as before.
   - **Always ask**: Purser asks, and refuses the write when the app cannot
     ask.
3. Select **Save**. The change applies to the next call, and the audit log
   records it.

An admin token can set the same thing over REST: `PUT /config` with
`{"ask_before": "when_supported"}` (`never`, `when_supported` or `always`), and
`DELETE /config/ask_before` returns to **Off**.

## What Purser asks about

Only these writes ask, and only when they would change something:

| Tool | Asks when | Example question |
| --- | --- | --- |
| `dispose_asset` | Always (it closes the account) | Close House (assets.house) on 2026-11-20? Left on the asset: 412,000.00 USD, posted as a change in value of -12,000.00 USD. Total gain: +38,000.00 USD. The account closes at zero. |
| `reconcile_account` | It would post an adjustment (not when the ledger already matches, or on a repeat of a recorded reconcile) | Reconcile Checking (assets.checking) to the statement balance of 1,040.00 USD on 2026-11-27? Purser posts a reconciliation adjustment of +40.00 USD, which needs review until it is explained or accepted. |
| `set_starting_balance` | It would set one, or remove one (not when the account already has one, or has none to remove) | Set the starting balance of Checking (assets.checking) from the bank? Purser posts 4,152.34 USD against Starting balances (equity.opening_balances), dated 2026-08-31. |
| `save_budget` | `activate=true` would replace the active budget | Make 'Plan B' the active budget? It replaces 'Plan A', which stays as a scenario. |

A dry run (`dry_run=true`) never asks. Purser builds each question itself from
the call, with the same dry run the tool offers, so the figure you see is the
one it would post. If the figure moves before you answer (a sync lands, say),
your answer does not count for the new figure and you are asked again.

## Which account did you mean

With **Ask when the agent's app can** or **Always ask**, an account named in a way that
matches several of your accounts is put to you as a choice instead of failing.
An agent that passes `account="Joint"` when two accounts are named Joint (or
their paths end in `joint`) gets a question listing both by name and path, and
the call continues with the one you pick. With **Off**, or an app that
cannot ask, the call fails as before: `account path 'Joint' not found`. An id
or a full account path is never questioned.

## When you say no

Saying no, or closing the question, writes nothing. The agent gets a plain
answer, not an error:

```json
{
  "declined": true,
  "answer": "decline",
  "message": "The person said no when asked to post a reconciliation adjustment. Nothing was written."
}
```

`answer` is `cancel` when the question was dismissed without an answer. A
declined choice of account is an error that says the account was not chosen.

## Which apps can ask

Purser cannot show you a question itself: the agent's app has to. The MCP
feature for this is called elicitation, and the setting does something only
when both of these are true of the app your agent runs in:

- **It supports elicitation.** The app declares this when it connects. Not
  every app does; look for "MCP elicitation" in your app's documentation.
- **It connects with MCP 2026-07-28 or later.** With that version the question
  travels in the reply and the app repeats the call with your answer. Purser's
  endpoint is stateless, so an older (handshake) MCP client cannot be asked
  even if it declares elicitation; it counts as an app that cannot ask.

For an app that cannot ask, **Ask when the agent's app can** changes nothing:
the agent goes ahead as before. **Always ask** refuses the writes on the list
above from that app. The settings page says the same, and the
[audit trail](#the-audit-trail) shows which happened for each call.

### Agents with nobody at the keyboard

Purser cannot know whether anyone is present. If you run an agent unattended
(a scheduled job, a background runtime), configure it not to declare
elicitation. With **Ask when the agent's app can** it then goes ahead as
before. With **Always ask** its writes on the list above are refused, with a message that says
so and where you can make the change yourself (for example the asset's page,
**Sell or dispose**, or the **Budgets** page, **Make active**).

## The audit trail

Each call row in the audit log (**Settings -> Audit log**) records what
happened with asking under `ask`: the setting, the question, and the outcome:
`asked` (the question went out; with MCP 2026-07-28 the answer arrives on the
next call row), `accepted`, `declined`, `cancelled`, or `unsupported` (the app
could not ask). An answer (`accepted`, `declined`, `cancelled`) also carries
`reported_by: "client"`: it is what the agent's app reported, which Purser
cannot verify. A declined write leaves no ledger change and no change row,
only the call rows.

See [Security model](../../explanation/security/#asking-you-before-a-write) for
how this sits with the agent acting on your authority.
