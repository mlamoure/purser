---
title: Have your agent watch for events
description: Let your agent hear when a bill is late, a budget line goes over or a bank login needs you, by polling or by signed webhooks to your agent gateway, without anyone at the keyboard.
---

Purser never notifies you itself: your agent does. Through the MCP Events
extension, an agent runtime subscribes to the things you ask it to watch
("tell me when a bill is late", "warn me when dining goes over budget",
"let me know if a bank login needs attention"), and Purser hands it each
event as it happens. The runtime can then start a turn with nobody at the
keyboard.

There are two ways to receive events. **Polling** works out of the box.
**Webhooks** need one setting from an admin first.

## What you can watch

| Ask your agent to watch for | Event |
| --- | --- |
| A bill that is late | `bill.late` |
| An account forecast to drop below its floor | `forecast.shortfall` |
| A budget line going over, or projected to | `budget.threshold` |
| A bank login that needs you to sign in again | `feed.auth_required` |
| A bank that stopped updating an account | `feed.stale` |
| A bank balance that disagrees with Purser | `balance.drift` |
| A new card in the suggestions inbox | `suggestion.created` |
| A subscription or bill that changed price | `recurring.price_changed` |
| A bill that came in far from what was expected | `variance.threshold` |
| A house or car whose value needs updating | `asset.stale` |
| New transactions | `transaction.posted` |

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

## Webhooks to your agent gateway

With webhooks, Purser POSTs each event to an address your agent platform
gives it, signed so the platform knows it came from this subscription. This
suits a runtime that cannot keep polling.

1. **Find the gateway's origin.** Your agent platform's documentation names
   the HTTPS address its event callbacks use, such as
   `https://agent-gateway.example.com`. The origin is the scheme, host and
   port only; leave out any path. Purser allows the whole origin, every path
   on it, so choose one that only receives events: a dedicated host name or
   port for the gateway's event endpoint, not one that also serves its admin
   pages or another API.
2. **Allow it in Purser.** As an admin, open **Settings -> Agents & API**,
   enter the origin under **Event callback origins** and save (or set
   `PURSER_EVENT_CALLBACK_ORIGINS`; see
   [Configuration](../../reference/configuration/)). The gateway may be on
   your home network, such as `https://192.168.1.30:8443`: what matters is
   that you listed it. Until at least one origin is listed, Purser sends no
   event webhooks to agents (webhooks an admin set up are separate).
3. **Ask your agent to watch.** The platform subscribes through Purser's MCP
   connection with the token it already uses. Purser checks the address is
   allowed and uses HTTPS, sends one signed challenge to prove the gateway
   expects it, and starts delivering. Each token gets a few of these
   challenges a minute, one at a time; renewing a subscription, or
   subscribing again to an address it already proved, needs none.

Webhooks need HTTPS with a certificate the Purser server trusts. Purser
never follows a redirect.

## See and end subscriptions

**Settings -> Agents & API -> Event subscriptions** lists each webhook
subscription: the event and its filters, the token that made it, where it
delivers, when it must be renewed by and how delivery is going. **End**
stops it at once and tells the gateway.

A subscription also ends by itself when:

- its token is revoked or expires (so revoking an agent's token silences
  its subscriptions too);
- the agent stops renewing it (leases last a day unless the agent asks
  for less, and never more than a week);
- its origin is taken off **Event callback origins**.

Polling has nothing to end: the agent simply stops polling, or you revoke
its token.

## When events arrive

Webhooks go out every two minutes. Events from the daily checks arrive
after those checks run: the forecast at 07:15 UTC, stale assets at 07:20,
budgets at 07:25. Feed events follow each bank sync, and `bill.late` is
checked with each delivery run. A gateway that is down gets each event
retried for about 15 minutes; after that the agent recovers it by resuming
from its last cursor.
