---
title: Work with your agent in the Purser UI
description: Ask about a transaction, request a change and review the result alongside your records.
---

In the web app, select a charge and ask “Have I paid this before?” Your
[connected agent](../connect-an-agent/) can look up earlier payments and
show them beside the register. You can also ask it to make a change, then
check exactly what it did.

## Ask about what you see

1. Choose **Ask Agent** and pick a transaction, account figure, budget line,
   bill or chart. Hold Shift while clicking to add items. Use **Ask about this
   page** to send the page and its current view in one step.
2. Write your question in the agent panel and choose **Ask**. The items
   stay in **About** while the conversation scrolls. The timeline shows the
   latest working note, then the answer and links to the rows it cites.
3. Send a follow-up in the same conversation or use a suggested change to
   fill the message box in **Change** mode. A violet pin on a transaction
   opens its most recent conversation. Open the agent button to browse
   **Conversations**. Opening an answer clears its new-answer mark for
   everyone signed in.

On the investment pages you can pick a figure (Your gain, Your return, a
benchmark, a holding's or a lot's return), the Value or Growth % chart,
**Where the change came from** and the breakdown table or one of its rows.
The request carries the scope, period, benchmarks, columns and "as of" day
you are looking at, and Purser works the figure out again when you send it.
For some items the composer offers starting questions you can send or edit.

You can also pick a holding (an account's row, a holding across your
accounts or under a tax type, the totals on a holding's page) or a lot (a row
of the Lots card or under an opened holding, the shares not in a lot, or a
vest's lot). A lot's drawer has its own **Ask** button. To ask about several
items at once, such as two holdings to compare, choose **+ Add**
in **About** and pick the next one: your words and the mode stay. A
holding with an open or recent conversation shows a pin on its row.

On the **Allocation** tab you can pick **Your asset mix** or one of its
classes, **Where each class sits**, the **Unclassified** card and **Mix over
time**. Purser reads the mix again when you send the request; the mix over
time counts past days with today's mixes. **Have Agent classify them** on the
Unclassified card opens a change request with each unclassified holding as an
item (up to 20; with more, one item for all of them), for your agent to set
each fund's mix from its fact sheet.

On the **Tax** tab you can pick the tiles (each one, or all four), **Turning
long-term soon** and its lots, a row of **Not sold yet** (a holding, or a lot
in the By lot and Losses only views) and its Total, and a sale of **Sold in**
the year and its totals. The request carries the tax year you are looking
at, and Purser reads the figures again when you send it. A holding row is the
tab's own figures for its lots in that account. When you ask your agent to
reverse a sale recorded in Purser, it reverses the whole sale, every lot it
drew, not only the row you picked. Purser reports gains and terms, not tax
owed; your agent may suggest what to do before year end, but the broker's
1099-B stays the filing record.

In **What if I sell…** on the Tax tab, **Ask your agent about this sale**
sends the sale you set up (the holding, the shares, and the method or the
lots you chose) as a question. Purser works the estimate out again when you
send it, at the latest price; your agent can compare other methods by asking
Purser, and nothing is recorded.

## Request and review a change

Choose **Have Agent change…**, pick what the change applies to and describe
what you want. While the agent works, the conversation shows its latest
note and the number of items it has changed so far. After the answer, open
**Worked for** to read the notes. If you leave the conversation, a line
above the page shows the request's progress or result. Choose **Show** to
open it. Changed rows on screen briefly glow, show their previous values
struck through and name the agent that changed them.

A **Changed** box sits under each answer that changed something. It shows
each item's before and after values when Purser recorded a difference.
**not reported** marks an item the agent left out of that answer's list.
Open **Details** to read what the agent reported, see Purser's dated record,
open row history and see undo instructions where available. If the agent worked on
other requests at the same time, Details says so. When a rename rule
applies to history, Details shows each reported payee alias by its own ID.

Use **Ask** for a question and **Change** to request an edit. Both modes use
the permissions you already granted the agent's token.

## When the agent is away

Requests wait in the shared queue when your agent is away. The queue chip
shows the waiting count. Any signed-in person can clear the waiting items
after confirming. Conversations and answers are shared by everyone signed in.
An unanswered item expires after the configured number of days in the
queue. Open a cleared or expired conversation and choose **Resend** to send its
latest unanswered message and anchors as a new request.

## Connect your agent

See [which agents can answer from inside Purser](../../explanation/agents-and-purser/#what-your-client-supports).

When setting up your first agent, choose **Connect your AI agent** in the
agent group and follow the steps.
A Purser admin creates an access token in **Settings → Agents & API →
Tokens**. A read token can pick up and answer a request. Ledger changes
need the existing write access. Copy the connection instructions into your
agent and have it follow the `purser-ui` skill.

- **Socket.** Your agent can open `/agent-ui/socket` on the Purser host.
  Use `wss://` on HTTPS or `ws://` on an HTTP LAN install. Send the bearer
  token in the upgrade header or the first authentication frame. The socket
  announces requests. Your agent claims them, posts activity, and answers
  over REST or MCP. See the [reverse proxy and Helm WebSocket settings](../../reference/configuration/#websockets).
- **Poll.** Have your agent call `list_agent_requests` over MCP or
  `GET /agent-requests` over REST. That works without a socket.
- **Event.** Subscribe to [`agent_request.queued`](../../reference/events-webhooks/#agent-request-events)
  as a signal to wake your agent and have it check the queue. A subscription
  can also listen for `agent_request.answered`.

The agent group shows whether a socket is open or an agent request call was
heard recently. When your agent is away, hover over, focus or tap the agent
button to see when the agent was last heard from, the socket address and
**Copy instructions**. On a touch screen, tap the agent button again to open
the agent panel.
For clients that install skills locally, see [Use Purser's agent skills](../agent-skills/).

## Read conversations through the API

- `GET /agent-requests` returns the conversation subject, the number of additional
  items the person picked, and the latest question, follow-up or answer. Use
  `last_text` for its first 120 characters, `last_from` and `last_own` for who
  wrote it, and `last_at` for when. Answer previews remove Markdown formatting
  before taking the first 120 characters. `text_preview` gives the person's latest
  message.
- `GET /agent-requests/{id}` returns the conversation. `own` identifies the
  signed-in reader's questions and follow-ups. `worked_seconds` on an answer
  tells how long its claim ran, when known. `working_on` identifies the message
  the current claim is addressing. An answer's `in_reply_to` identifies the
  message that was current when its claim began. A follow-up sent during a claim
  waits for the next claim. For a signed-in reader, each answer
  links to items outside that answer's report and adds account names where they
  help distinguish links with the same label.
- `GET /agent-requests/{id}/changes` and `agent_request_changes` return the
  agent's report and Purser's audit record. Use `answer_id` to find the record
  rows for an answer. Writes made before a release or a time-out join the next
  answer. A null `answer_id` marks a write still waiting for an answer. The
  record labels an entity when it can, even if the agent left it out of its
  report. A sign-in response adds account names to same-named reported items
  where an account is available. The record includes a transaction's cleared mark
  and a schedule's estimate and payment modes when those values were recorded.
  The modes stay visible when amounts are withheld.
- In the changes read for a signed-in person, `answer_changed` and
  `active_changed` count distinct changed entities per answer and in work in
  progress. Each record row without an entity ID counts as one. Use
  `answer_record_counts` and `active_record_count` for audit rows in the
  answer's producing claim and the open claim, respectively,
  and `overlap_answers` for answers whose claim overlapped another request
  held by the same token. `overlap` covers all of the conversation's claims.

All three REST reads are available [over `/live`](../../reference/live/).
Previews and labels follow the conversation's `withhold` rules.

## Change the settings

In **Settings → Agents & API → Agent Purser UI integration**, everyone can
view the settings and an admin can change them. **Show agent tools** controls
the tools shown in the Purser UI. Set a **Custom name** or leave it empty to
show **Agent**. Use the Purser robot or choose a Material Symbols icon by
name. By default, **Unanswered items expire after** is set to seven days.
