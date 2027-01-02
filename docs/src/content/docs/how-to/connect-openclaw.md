---
title: Connect OpenClaw
description: Give the agents on your OpenClaw gateway access to Purser, with a token you create, the Purser skill, and a webhook that wakes an agent when you ask from the app.
---

[OpenClaw](https://docs.openclaw.ai/) is an agent platform you run yourself.
Its gateway holds your agents, and you talk to them from a chat app or a
browser. Purser connects to the gateway as an MCP server, and your agents then
have Purser's tools.

You need a Purser that is running, an OpenClaw gateway with an agent that
already answers you, and a terminal on the gateway's machine. This page says
what we recommend and why. Its OpenClaw steps are checked against OpenClaw's
documentation ([Connect MCP servers](https://docs.openclaw.ai/tools/mcp)) and
the command help of OpenClaw 2026.12.26.

## What OpenClaw and your model provider see

Your bank connection stays in Purser. An agent sees what it asks Purser for
with the token you give it, and nothing else.

- **Your model provider.** What an agent reads from Purser becomes part of its
  conversation, and OpenClaw sends the conversation to the model you chose for
  that agent. With a hosted model, that provider receives it under its own
  terms. With a model on your own hardware, no provider does.
- **Your gateway.** OpenClaw keeps transcripts of conversations on the
  gateway's disk, in their original text. Anyone who can read its state
  directory (`~/.openclaw`) can read them.
- **Your chat app.** An answer sent to you on Telegram, Slack or another
  channel passes through that service.
- **The people who can message the agent.** Everyone who can message an agent
  shares its tools, so they can ask about your finances too. We recommend
  letting only people you would show your finances to message an agent that has
  Purser: see OpenClaw's
  [Access control](https://docs.openclaw.ai/gateway/security/access-control).

An agent can ask Purser to leave out payee names, descriptions and single
amounts it does not need: see
[Privacy and agents](../../explanation/privacy-and-agents/).

## Choose the address

OpenClaw connects to Purser's address plus `/mcp`. Which address depends on
where the gateway runs:

| The gateway runs | Use | First |
| --- | --- | --- |
| On the Purser machine | `http://localhost:8000/mcp` | Nothing to set up. |
| On another machine at home, or in a container | `http://192.168.1.20:8000/mcp`, with your Purser machine's address | [Open Purser to your home network](../docker-compose/#another-machine-on-your-home-network). In a container, `localhost` is the container itself. |
| Somewhere else, such as a rented server | `https://purser.example.ts.net/mcp` | [Put Purser on your Tailscale network](../tailscale/), and the gateway's machine too. |

We recommend the first that fits. On one machine the token never crosses a
network. Plain `http` at home sends it unencrypted, so use it only on a network
you trust; the Tailscale address is encrypted, at home too. Do not open Purser
to the internet for this.

## Create a token in Purser

In Purser, open **Settings -> Agents & API** and create a token. We recommend
one that only OpenClaw uses: the audit log then shows what OpenClaw did, and
you can revoke it without touching anything else.

- A `read` token lets your agents see your finances and answer requests from
  the Purser app.
- A `read + write` token also lets them make the changes you ask for.

Which one you give is your choice. Neither lets an agent create tokens; that
needs the `admin` scope, which is for trusted administration.
[How agents work with Purser](../../explanation/agents-and-purser/#tokens-and-what-they-allow) explains the scopes.

## Connect the gateway

Run these steps on the gateway's machine, as the user the gateway runs as. We
recommend keeping the token in the gateway's environment rather than in
`openclaw.json`, as OpenClaw does: you can then share or back up the
configuration without it.

1. Open `~/.openclaw/.env` in an editor (create it if it is missing) and add
   this line, with your token:

   ```bash
   PURSER_TOKEN=YOUR_TOKEN
   ```

   Keep the file readable only by you: `chmod 600 ~/.openclaw/.env`. If the
   gateway runs in a container, you can set `PURSER_TOKEN` in the container's
   environment instead.

2. Add Purser, with the address you chose:

   ```bash
   openclaw mcp add purser --url http://localhost:8000/mcp \
     --transport streamable-http \
     --header 'Authorization=Bearer ${PURSER_TOKEN}' \
     --no-probe
   ```

   Keep the single quotes: they leave `${PURSER_TOKEN}` for OpenClaw to fill
   in. The header is written with `=`, not with a colon. `--no-probe` saves
   the entry without connecting, which OpenClaw requires while the gateway is
   running.

3. Restart the gateway, so that it reads the new variable:

   ```bash
   openclaw gateway restart --safe
   ```

   `--safe` lets running work finish first, for a limited time.

Step 2 writes this to `openclaw.json`. You can add it there yourself instead:

```json
{
  "mcp": {
    "servers": {
      "purser": {
        "url": "http://localhost:8000/mcp",
        "transport": "streamable-http",
        "headers": { "Authorization": "Bearer ${PURSER_TOKEN}" }
      }
    }
  }
}
```

### Check it

Send your agent this message:

```text
Call Purser's describe tool and tell me which accounts you can see.
```

Check the list against Purser. The call also appears in Purser under
**Settings -> Audit log**.

### Choose which agents have Purser

Every agent on the gateway gets Purser's tools, unless its tool settings say
otherwise. If you run several, we recommend leaving Purser to the one that
needs it, and denying it to the others in `openclaw.json`:

```json5
{
  agents: {
    entries: {
      "another-agent": { tools: { deny: ["purser__*"] } },
    },
  },
}
```

Agents that share one token look the same to Purser. Its audit log names the
token, not the agent.

## Install the Purser skill

Your Purser already serves its how-tos for whole jobs, such as a weekly review
or a budget, and any agent can read them with the `read_skill` tool. We
recommend installing the skill folder as well, because OpenClaw then knows from
the start of a conversation when Purser applies.

Get the release you run (`docker-compose.yml` names it, in the form
`vYYYY.M.PATCH`) and install its `skills/purser` folder:

```bash
git clone --depth 1 --branch vYYYY.M.PATCH https://github.com/mlamoure/purser.git purser-release
openclaw skills install ./purser-release/skills/purser
```

This installs it for your default agent. Add `--agent my-agent` for another
one, or `--global` for all of them. When you upgrade Purser, do it again with
the new release and add `--force` to replace the old copy.
[Give your agent Purser's skills](../agent-skills/) lists what the skills cover.

## Answer requests from the Purser app

When you choose **Ask Agent** in Purser, the request waits in a queue for your
agent ([Work with your agent in the Purser UI](../agent-ui/)). OpenClaw does
not watch that queue by itself: something has to start an agent turn. A `read`
token is enough to claim and answer a request; one that asks for a change needs
`read + write`.

### Ask your agent to look

Send your agent this message once before your first request. The buttons for
asking stay unavailable in Purser until an agent has checked the queue.

```text
Check Purser for requests waiting for you and answer any you find.
```

### Have Purser wake your agent

We recommend a webhook for this: your agent runs only when there is a request,
so an empty queue costs nothing.

1. Turn hooks on in OpenClaw and add a webhook in Purser, as
   [Send events to OpenClaw](../openclaw-webhooks/) describes. You need to be
   a Purser admin, and Purser needs to reach the gateway's address.
2. In **Agent**, name an agent that has Purser's tools.
3. In **Instruction**, write:

   ```text
   Check Purser for requests waiting for you, claim them and answer them in Purser. Then reply NO_REPLY.
   ```

   `NO_REPLY` tells OpenClaw to send nothing to your chat. The answer is in
   Purser.
4. Under **Events**, tick only `agent_request.queued`. Use a second webhook
   for anything else you want to hear about, because its instruction differs.

What to expect:

- **How long you wait:** Purser sends events every two minutes, and the agent
  then needs its time to answer.
- **What it costs:** one agent turn for each request and each follow-up you
  send, charged by your model provider.
- **What Purser shows:** your agent as not connected once five minutes pass
  without a check. That is normal here. You can still send requests.

### Or have your agent look on a schedule

If Purser cannot reach your gateway, let OpenClaw check the queue itself:

```bash
openclaw automations add --name "Purser requests" --every 15m \
  --session isolated --no-deliver \
  --message "Check Purser for requests waiting for you and answer them in Purser."
```

Add `--agent my-agent` if your default agent does not have Purser's tools. Each
check is a full agent turn, even when the queue is empty, so a longer interval
costs less. You wait up to one interval. A request that no agent takes expires
after seven days, unless you changed that in Purser's settings.

## Get told when something happens

"Tell me when the refund lands" or "tell me when a bill is late" needs an event
from Purser. We recommend the same kind of webhook: it can filter by account,
amount and words in the payee, and it works between two machines on your home
network. [Send events to OpenClaw](../openclaw-webhooks/) has the steps.

An agent can also subscribe for itself, as
[Have your agent watch for events](../watch-for-events/) describes. In OpenClaw
that takes its [MCP Events](https://docs.openclaw.ai/automation/mcp-events)
plugin, which is off by default, builds on an experimental specification and
needs a public `https` address for the gateway's callbacks.

## Disconnect

- **In Purser:** revoke the token under **Settings -> Agents & API**. This
  ends OpenClaw's access at once. On the **Events** tab there, turn off the
  webhooks you added.
- **In OpenClaw:** run `openclaw mcp unset purser`, and delete the
  `PURSER_TOKEN` line from `~/.openclaw/.env`. If you added the scheduled
  check, find it with `openclaw automations list` and remove it with
  `openclaw automations rm` and its id.
- **What stays:** the skill folder, in the agent's workspace under
  `skills/purser`, until you delete it; and what your agents already read, in
  OpenClaw's transcripts.

## If something fails

| Symptom | Cause | Fix |
| --- | --- | --- |
| `--header entries must use KEY=VALUE` | The header was written with a colon. | Write `Authorization=Bearer ...`, as in [Connect the gateway](#connect-the-gateway). |
| `Probing a server needs the Gateway stopped` | `openclaw mcp add` tried to connect while the gateway was running. | Add `--no-probe`. |
| `MCP server "purser" already exists` | You added it before. | Run `openclaw mcp unset purser`, then add it again. |
| The gateway logs `authentication refused (401)` | The token is mistyped, revoked or expired. | Check it in `~/.openclaw/.env`, or create a new one, and restart the gateway. |
| The gateway logs a warning that `PURSER_TOKEN` is missing | It started without the variable. | Add the line to `~/.openclaw/.env` and restart the gateway. |
| HTTP 421 `misdirected request` | Purser does not know the name OpenClaw used. | Use the address the answer names, or add the name to `PURSER_ALLOWED_HOSTS` and restart Purser. |
| No answer from Purser's address | `localhost` was used from another machine or a container, or Purser is not open to your home network. | See [Choose the address](#choose-the-address). |
| OpenClaw lists Purser, but the agent has no Purser tools | The agent's tool settings leave them out: the `minimal` profile has no MCP tools, a `deny` entry covers them, or a sandboxed agent needs them on a second list. | Use the `coding` or `messaging` profile, remove the `deny` entry, or add `purser__*` to `tools.sandbox.tools.alsoAllow`. See OpenClaw's [tool policy](https://docs.openclaw.ai/gateway/config-tools/tool-policy). |
| Purser's buttons for asking are unavailable | No agent has checked the queue yet. | [Ask your agent to look](#ask-your-agent-to-look) once. |
| A request stays in the queue although the webhook is on | OpenClaw did not accept the event, or the agent has no Purser tools. | Open **Show deliveries** on the webhook. A `200` there means OpenClaw started the turn: look at that run in OpenClaw. |

## Related

- [Connect an agent](../connect-an-agent/#check-the-connection) explains how to check the connection.
- [Send events to OpenClaw](../openclaw-webhooks/): the webhook, its filters
  and its retries.
- [Work with your agent in the Purser UI](../agent-ui/): asking from inside
  Purser.
- [Ask before an agent writes](../ask-before-writes/): a question before a few
  of the larger changes.
