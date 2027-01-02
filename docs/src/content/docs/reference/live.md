---
title: Live updates
description: The /live WebSocket — subscribe to any REST read and receive its new answer whenever a change affects it, with the same authentication and the same bodies as REST.
---

Anything you can read over the [REST API](../rest-api/) you can also
subscribe to on `/live`. A subscription is exactly a `GET` operation from
`openapi.json`; Purser answers it with the same handler, the same response
body and the same permission checks as the REST call, and sends the answer
again whenever a change affects it. The Purser UI reads everything this way
while the socket is open.

## Connecting

Open `wss://<your Purser host>/live` (`ws://` on an HTTP LAN install).

- **In a browser** signed in to Purser, the session cookie authenticates the
  socket; it must be opened from Purser's own pages.
- **Any other client** sends its access token in the first message, within
  five seconds, and never in the URL:

  ```json
  {"type": "auth", "token": "<access token>"}
  ```

  Send another `auth` message with a fresh token before the current one
  expires; your subscriptions carry over. When your token is replaced (a
  refresh), Purser sends `{"type": "auth_required"}`: send the new token
  within 30 seconds or the socket closes. It closes with code `4401` when the
  token expires or is revoked.

Purser answers with `ready`:

```json
{"type": "ready", "protocol": 1, "max_subscriptions": 200, "expires_at": "2026-12-20T12:00:00Z"}
```

## Subscribing

```json
{"type": "subscribe", "id": "balance", "path": "/accounts/3f0c.../balance", "query": {"as_of": "2026-12-01"}}
```

- `id` is yours (up to 64 characters). Subscribing again with the same `id`
  replaces the subscription.
- `path` is the request path as you would send it to REST (percent-encoded),
  and `query` its parameters as an object; a parameter that repeats is a
  list.
- Add `"etag"` with the last ETag you received to ask "has this changed?":
  Purser answers `unchanged` or a fresh `snapshot`. Do this after a
  reconnect; Purser keeps no history to replay.

Purser's answers:

| Message | Meaning |
| --- | --- |
| `{"type": "snapshot", "id", "etag", "status", "body"}` | The first answer. `status` and `body` are what the REST call returns, an error included. |
| `{"type": "update", "id", "etag", "status", "body"}` | A change affected the answer; this is the new one. Nothing is sent when it did not change. |
| `{"type": "unchanged", "id", "etag"}` | Your `etag` is still current. |
| `{"type": "refetch", "ids": [...]}` | You fell behind and these answers were dropped: subscribe to them again with your last ETag. |
| `{"type": "error", "id", "code", "detail"}` | The subscription was refused: `not_live`, `not_found`, `bad_request`, `too_many`, `too_large` (read it over REST) or `unavailable`. |
| `{"type": "auth_required"}` | Your token was replaced: send the new one in an `auth` message. |
| `{"type": "changed", "entities": [...]}` | Which rows a change touched (ids only), for highlighting them. `{"type": "changed", "bulk": true}` names none. |

Unsubscribe with `{"type": "unsubscribe", "id": "balance"}`. A connection
holds at most 200 subscriptions, and a message you send may be at most 16 KiB.
An `update` can be the first answer you receive for a subscription. One token
holds at most 20 sockets: opening another closes the oldest with `4429`. An
`auth` message within two seconds of the previous one is answered
`{"type": "error", "code": "auth_too_soon"}` and ignored. A client address may
hold ten sockets that have not yet sent their token; behind a reverse proxy
that Purser does not trust (`FORWARDED_ALLOW_IPS`), every client shares the
proxy's address, so set that variable.

## What can be subscribed

Every `GET` in `openapi.json` carries an `x-purser-live` field: either the
topics it reads (`{"topics": ["ledger", "schedules"]}`) or why it cannot be
subscribed (`{"not_live": "file download"}`). File downloads, secrets,
sign-in steps and redirects, and answers that depend on the request itself are
not live; everything else is.

Updates arrive about a third of a second after the change commits. A read of
the agent's presence, and anything else that moves with time alone, is
checked again every 30 seconds, and everything is checked again when the
household's day changes.

The agent panel can subscribe to its conversation list, each open conversation
and its record of changes. The live updates include the current claim's message
ID, each answer's message and the signed-in reader's change counts and overlap
by answer. See [Read conversations through the API](../../how-to/agent-ui/#read-conversations-through-the-api).

## When the connection goes quiet

After 30 seconds without a message, the web app checks the connection.
If nothing comes back within 10 seconds, the app reconnects. It also retries
if a new connection takes more than 10 seconds to become ready.

A page waits up to 15 seconds for a live read before trying HTTP.
The HTTP read has its own 15-second limit.

## Without WebSockets

When a proxy refuses the upgrade, read over REST as usual. The Purser UI then
refreshes the agent requests it shows every 30 seconds. See the
[proxy settings](../configuration/#websockets).
