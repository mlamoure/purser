---
title: Have your agent watch for events
description: Get alerts from your agent when a bill is late, a budget runs over or a bank needs your attention.
---

Ask your agent to “tell me when a bill is late” or “warn me when dining
goes over budget.” With the MCP Events extension, your agent can subscribe
to those events and notify you even when you're away from the keyboard.

There are two ways for an agent to receive events. **Polling** works out of
the box. An **event subscription**, where Purser sends each event to the
agent's gateway, needs you to allow the gateway's address first.

This page is about agents subscribing for themselves: the **Event
subscriptions** card on **Settings -> Agents & API -> Events**. To have
Purser post events to a place you choose, without an agent asking (your
OpenClaw gateway, or a receiver you run), add a webhook under **Webhooks** on
the same tab instead: see [Send events to OpenClaw](../openclaw-webhooks/).
[Connect OpenClaw](../connect-openclaw/#get-told-when-something-happens) says
which of the two we recommend there. A webhook can filter by account, category, amount, money in or out and words in
the payee or description, carries the payee and the bank's description, and
skips the corrections an edit writes unless asked for them.

If your client lacks the Events extension, ask it to check for changes during a conversation or on a schedule. See [what each client supports](../../explanation/agents-and-purser/#what-your-client-supports).

## What you can watch

| Ask your agent to watch for | Event |
| --- | --- |
| A bill that is late | `bill.late` |
| An account forecast to drop below its minimum or a card to exceed its credit limit | `forecast.shortfall` |
| A budget line going over, or projected to | `budget.threshold` |
| A bank login that needs you to sign in again | `feed.auth_required` |
| A bank that stopped updating an account | `feed.stale` |
| A bank that starts sending amounts with the opposite sign | `feed.sign_changed` |
| A bank balance that disagrees with Purser | `balance.drift` |
| A new card in the suggestions inbox | `suggestion.created` |
| A subscription or bill that changed price | `recurring.price_changed` |
| A bill that came in far from what was expected | `variance.threshold` |
| A house or car whose value needs updating | `asset.stale` |
| Loan terms set or removed | `loan.terms_set` |
| An interest rate change on a loan | `loan.rate_changed` |
| A request queued in the [agent panel](../agent-ui/) | `agent_request.queued` |
| Your agent finishing a request | `agent_request.answered` |
| New transactions | `transaction.posted` |
| A transaction voided so it no longer counts | `transaction.voided` |
| A voided transaction restored | `transaction.restored` |

Most take filters, so the agent hears only what matters: an `account` or
`category` path (it matches everything beneath it too), a `min_amount`, a
suggestion `kind` or a budget `level`. The
[reference](../../reference/events-webhooks/#event-types-for-agents) lists
which filters each event takes and what its payload holds.

Payloads are short on purpose: ids, paths, dates and amounts, never a payee
name or a description. The agent looks up the detail with Purser's tools
when it needs it. If you would rather amounts never travel with an event,
have the agent subscribe with `"withhold": ["amount"]`.

## Poll (no setup)

Any token with the read scope can poll. The agent's runtime calls
`events/poll` with an event name, its filters and the cursor from its last
poll, and Purser answers with what happened since, plus a suggested wait
(`nextPollMs`, one minute). Nothing is stored on Purser's side, so a runtime
that was off for a while just polls again with its cursor and catches up
(at most 30 days back, or less if it asks with `maxAgeMs`).

## Delivery to your agent gateway

With an event subscription, Purser POSTs each event to an address your agent
platform gives it, signed so the platform knows it came from this
subscription. This suits a runtime that cannot keep polling.

Purser sends an agent's events only to addresses you allowed, and the list
starts empty. You do not have to find or type the address: your agent asks
for it and you allow it.

1. **Ask your agent to watch.** The platform subscribes through Purser's MCP
   connection with the token it already uses, naming the HTTPS address its
   event callbacks use. The first time, Purser does not know that address: it
   refuses, records the request and tells the agent it is waiting for you.
   Nothing is sent to the address.
2. **Allow it.** As an admin, open **Settings -> Agents & API -> Events**.
   Under **Waiting for you** the request names the token that asked and the
   address, such as `https://agent-gateway.example.com`. Check that it is your
   agent platform's, then select **Allow**. The address may be on your home
   network, such as `https://192.168.1.30:8443`. **Dismiss** says no: the
   request leaves the list and the agent is told not to ask again.
3. **The agent subscribes again.** Purser now sends one signed challenge to
   prove the gateway expects it, and starts delivering. Each token gets a few
   of these challenges a minute, one at a time; renewing a subscription, or
   subscribing again to an address it already proved, needs none.

Allow an address only if you recognise it. Events carry amounts, dates and
account paths, and an allowed address receives them for as long as an agent
keeps a subscription to it. Purser allows the whole origin (scheme, host and
port), every path on it, so the right address is one that only receives
events: a dedicated host name or port for the gateway's event endpoint, not
one that also serves its admin pages or another API.

### Other ways to allow an address

- **Type it.** Under **Event callback origins** on the same tab, enter the
  origin (scheme, host and port, no path) and save, or set
  `PURSER_EVENT_CALLBACK_ORIGINS`; see
  [Configuration](../../reference/configuration/).
- **Have an admin token allow it.** A token with the `admin` scope can do
  what the button does: `GET /events/callback-requests` lists the waiting
  requests, `POST /events/callback-requests/{id}/approve` allows one and
  `DELETE /events/callback-requests/{id}` dismisses it. The refusal an agent
  gets names the request's id. An agent with a `read` or `write` token cannot
  allow its own request.

A request you allow leaves the list. One you dismiss, or neither allow nor
dismiss, lapses 30 days after the agent last asked. A token can have at most
five addresses waiting or dismissed at a time, and Purser records only a
plain `https` address: one written with look-alike characters, or with a
wildcard (`*`), is refused without being shown to you.

The gateway's address needs HTTPS with a certificate the Purser server
trusts. Purser never follows a redirect.

## See and end subscriptions

**Settings -> Agents & API -> Events** lists each agent's subscription under
**Event subscriptions**: the event and its filters, the token that made it, where it
delivers, when it must be renewed by and how delivery is going. **End**
stops it at once and tells the gateway.

The list also says when Purser cannot read something. **Held since** means
the stored subscription does not decrypt with the key the delivery job has:
nothing is sent until it reads again (the agent renewing it, or every
Purser process restarted with the current key, usually after a key
rotation), and it ends after 24 hours otherwise. A count of events that
**cannot be read yet** or were **skipped** means single events did not
decrypt: the others are delivered as usual, and one is skipped only after a
day of retries, with an entry in the audit log. See
[events that cannot be read](../../reference/events-webhooks/#events-that-cannot-be-read).

A subscription also ends by itself when:

- its token is revoked or expires (so revoking an agent's token silences
  its subscriptions too);
- the agent stops renewing it (leases last a day unless the agent asks
  for less, and never more than a week);
- its origin is taken off **Event callback origins**.

Polling has nothing to end: the agent simply stops polling, or you revoke
its token.

## When events arrive

Subscriptions are delivered every two minutes. Events from the daily checks arrive
after those checks run: the forecast at 07:15 UTC, stale assets at 07:20,
budgets at 07:25. Feed events follow each bank sync, and `bill.late` is
checked with each delivery run. A gateway that is down gets each event
retried for about 15 minutes; after that the agent recovers it by resuming
from its last cursor.
