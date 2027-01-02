---
title: How agents work with Purser
description: See which agents can answer questions, pick up requests from Purser or tell you when something happens, and what each token allows.
---

You can ask your agent about a charge, select that charge in Purser and ask
about it there, or have your agent tell you when a refund arrives. Each
starts in a different place. You can use Purser without an agent, and you
can use any of these features your agent supports.

## Ask your agent about your money

Ask “How much did I spend on groceries last month?” in your usual
conversation with your agent. Your agent calls Purser with a token you
create, gets the spending total and answers you there. Every client below
can do this through the Model Context Protocol (MCP), and a program you
write can also call Purser's REST API with the same token.

[Connect an agent](../../how-to/connect-an-agent/)

## Ask from inside Purser

When you choose **Ask Agent** and ask about a charge, Purser queues your
question without calling into your agent. Your agent finds it by keeping
a socket open, checking the queue every so often (polling) or waking up
when an event arrives. It calls Purser to claim the request and post its
answer beside your records.

[Ask about what you see in Purser](../../how-to/agent-ui/)

## Be told when something happens

For “Tell me when my refund arrives,” your agent can check for new events,
subscribe to them, or you can set up a webhook that sends matching events to its
gateway. A gateway is the service that accepts messages for your agent.
The signal that wakes an agent for a question in Purser is one of these
events, called `agent_request.queued`.

[Have your agent watch for events](../../how-to/watch-for-events/) or
[send events to OpenClaw](../../how-to/openclaw-webhooks/).

## What your client supports

Your agent can check for changes itself or receive events at a gateway.

| Client | Ask your agent | Ask from inside Purser | Be told about events |
| --- | --- | --- | --- |
| Claude Code | Works by design | Works by design | Works by design |
| Claude Desktop | Works by design | While a session is open | While a session is open |
| Codex | Works by design | Works by design | Works by design |
| Gemini CLI and Code Assist | Works by design | Works by design | Works by design |
| OpenClaw | Works by design | Works by design | Works by design |
| Meta Muse | Tested | Tested | Works by design |
| Any other MCP client | Works by design | Works by design | Works by design |

Command-line agents such as Claude Code, Codex and Gemini CLI can act only
while running. Keep a session running or schedule one to check for events
and requests from the app, or run a receiver that starts the agent when
Purser sends an event.

**Tested** means we tried it from start to finish with that client.
**Works by design** means the interfaces fit, but we haven't verified the
whole exchange with that client.
**While a session is open** means you can ask the agent to check for
requests or changes during a conversation.

Opening a session alone doesn't start a check. Ask your agent to look for
waiting requests with `list_agent_requests` or to check for a change such
as a refund. Muse can do either on a schedule, so you may hear back only
at the next check. OpenClaw can start a turn when a webhook arrives.

## Tokens and what they allow

You choose the scopes on a token when you create it. The same scopes apply
whether your agent uses MCP or REST. For example, you can ask about a bill
with `read` alone. To have your agent record the payment too, the token
needs `write` as well.

- **`read`** lets your agent use the read tools and resources across your
  accounts. It can see balances and transactions, run reports, and pick up
  and answer requests from Purser.
- **`write`** lets your agent make changes on your behalf. It can record
  transactions, edit schedules and create rules. It can also propose a rule
  for you to review when it spots a pattern on its own.
- **`admin`** lets the holder manage tokens and configuration through REST.
  It also allows replacing an existing bank feed with `map_feed_accounts`
  and `replace_feed`. Reserve this scope for trusted administration.

A token with only `read` and `write` cannot create tokens or give itself
more access. Purser logs every agent call that reads or changes your
finances against the token it used. You can reverse changes and
[revoke a token](../security/#who-can-revoke-a-token) to stop further access.

## What leaves your server

Your bank connection stays on your server. Your agent may send the details
it reads to its model provider. Transaction events sent by a webhook you
set up can carry the payee and the bank's description to your agent's
gateway. Events your agent subscribes to over MCP leave those two fields
out, though the agent can ask for them separately.

[Privacy and agents](../privacy-and-agents/)
