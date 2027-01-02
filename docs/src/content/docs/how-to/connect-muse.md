---
title: Connect Meta Muse
description: Reach a Purser at home from Meta's Muse over your own Tailscale network, with a token you create and access you limit.
---

Muse is Meta's personal agent. It runs on a computer in Meta's cloud, so it
cannot see a Purser on your home network. Muse has a Tailscale connector: it
joins your Tailscale network (your tailnet) as a device of its own and reaches
Purser there. Purser stays off the internet.

You need a Purser that is running, a Tailscale account where you are an admin,
and a Muse account. Allow about fifteen minutes.

## What Muse and Meta see

Your bank connection stays in Purser. Muse sees what it asks Purser for with
the token you give it, and nothing else.

- Muse keeps the token in its secure credentials store. You type it into
  Muse's own prompt, never into the chat.
- What Muse reads from Purser becomes part of your interactions with Muse,
  held on Meta's side. Meta may use those interactions to improve its AI
  unless you turn that off in Muse under **Settings**, **Data controls**.
- A `read` token lets Muse see your finances and answer requests from the
  Purser app. A `read + write` token, which the token screen creates unless
  you change it, also lets Muse make the changes you ask for. Which one you
  give it is your choice.
- Muse can ask Purser to leave out payee names, descriptions and single
  amounts it does not need: see
  [Privacy and agents](../../explanation/privacy-and-agents/).

## Put Purser on your tailnet

Muse needs an `https://` address for Purser on your tailnet, such as
`https://purser.example.ts.net`. Follow
[Use Purser over Tailscale](../tailscale/) as far as
[Tell Purser its tailnet address](../tailscale/#tell-purser-its-tailnet-address),
then come back here. Either setup described there works for Muse.

## Limit what Muse can reach

Muse signs in to Tailscale as you. Without the steps below its device would
reach everything you can reach on your tailnet. Give it a tag whose only
permission is Purser.

1. In the Tailscale admin console, open **Settings**, **Device management**
   and turn on **Device approval**. A new device then waits for you before
   it can connect to anything.
2. On the **Access controls** page, add two tags and one grant to your
   policy file:

   ```json
   "tagOwners": {
     "tag:muse":   ["autogroup:admin"],
     "tag:purser": ["autogroup:admin"],
   },
   "grants": [
     { "src": ["tag:muse"], "dst": ["tag:purser"], "ip": ["tcp:443"] },
   ],
   ```

   If your file already has `tag:purser`, leave that line and add the rest. If
   the Purser machine is one of your own devices and carries no tag, put its
   Tailscale address in `dst` instead, for example `"100.101.102.103"`.
3. In the same file, look for a rule with `"src": ["*"]`. A new tailnet starts
   with one that lets every device reach every other. Rules add up, so while
   it is there Muse can reach everything, whatever its tag. Change that
   `"src"` to `["autogroup:member"]`, which means devices signed in as a
   person. If you have other tagged devices or subnet routes, first add rules
   for what they need to reach.
4. Add a test, so that Tailscale refuses to save a policy in which Muse can
   reach more than Purser. In `deny`, put port 22 on Purser and the Tailscale
   address of another machine of yours, with a port, for example
   `100.101.102.104:22`. If the file already has a `"tests"` list, put the
   entry inside it:

   ```json
   "tests": [
     {
       "src": "tag:muse",
       "accept": ["tag:purser:443"],
       "deny": ["tag:purser:22", "100.101.102.104:22"],
     },
   ],
   ```

   If you used a Tailscale address in `dst`, use that address in place of
   `tag:purser` here too. When the test fails, Tailscale names the address
   Muse could reach and does not save the file. That is the point of the test:
   fix the rule that allows it, usually the one in step 3, and save again.

A tagged device no longer acts as you, so rules written for you or for your
other devices stop applying to it.

## Connect Tailscale in Muse

1. In Muse, open **Settings**, **Connectors**, find **Tailscale** under
   **Home** and choose **Connect**. Sign in to Tailscale when its page opens.
   Tailscale reports that the device `muse` is logged in and cannot connect
   until it is approved.
2. In the Tailscale admin console, open **Machines** and find `muse`, marked
   **Needs approval**. Open the menu at the end of its row, choose
   **Edit tags**, add `tag:muse` and save.
3. Open the same menu and choose **Approve**. Tag first, approve second: in
   that order Muse never holds your own access.

Muse says in the chat that it has joined your Tailscale network.

## Create a token in Purser

In Purser, open **Settings -> Agents & API** and create a token for Muse.
[How agents work with Purser](../../explanation/agents-and-purser/#tokens-and-what-they-allow) explains the
scopes. Keep the page open: you paste the token into Muse in the next step.

## Ask Muse to connect

Send Muse this message, with your own address:

```text
Connect to my Purser, the self-hosted personal finance app I run at home. It
is on my tailnet and offers an MCP server over streamable HTTP at
https://purser.example.ts.net/mcp, signed in with an API token sent as an
Authorization: Bearer header. Build a custom connector for it. Ask me for the
token through your secure credential prompt, not in this chat. Then call its
describe tool, tell me which accounts you can see, and save the connection so
you can use it in future conversations.
```

1. Muse answers with a **Purser** connector card. Choose **Connect**, then
   **Continue**, paste the token into **API key** and choose **Add**.
2. Muse asks to **share information with** your Purser address. Choose
   **Allow for this task**, or open the menu beside it and choose **Always
   allow this site** so that later conversations and scheduled checks do
   not stop to ask.
3. Muse lists the accounts it can see. Check them against Purser.

Muse writes its own client for Purser and keeps it as a custom connector. It
starts with Purser's read-only tools and adds a tool that changes something
when you ask for that change. With a `read` token, Purser refuses every change
to your finances, whatever Muse allows itself.

## Answer requests from the Purser app

When you choose **Ask Agent** in Purser, the request waits in a queue for
your agent ([Work with your agent in the Purser UI](../agent-ui/)). Purser can
announce a request over a socket or with a webhook event, but neither reaches
Muse: it runs only when you message it or a recurring task starts, so it keeps
no socket open, and it gives Purser no address to send an event to. Muse has
to look in the queue instead. Anything faster would have to come from Muse.

### Ask Muse to look

Send Muse this message once before your first request: the buttons for asking
stay unavailable in Purser until an agent has checked the queue.

```text
Check Purser for requests waiting for you and answer any you find.
```

On each check Muse reads Purser's own instructions for these requests, then:

1. lists the requests in the queue, oldest first;
2. claims one, so that no other agent takes it, and posts progress notes you
   can follow in Purser;
3. answers it in Purser.

A claim lasts 15 minutes, and each progress note renews it for another 15. If
Muse stops partway, the request goes back to the queue when the claim runs
out, and a later check finds it. A `read` token is enough to claim and answer
a request; one that asks for a change needs `read + write`.

### Have Muse look on a schedule

Choose **Always allow this site** for your Purser address first, or each run
stops for your approval. Then give Muse a recurring task:

```text
Every 15 minutes, check Purser for requests waiting for you and answer them.
Stay quiet unless you answered one.
```

- **How long you wait:** up to one interval, plus the time Muse takes to
  start and to answer.
- **What it costs:** every check is a full Muse run and counts against your
  usage allowance, even when the queue is empty. Muse accepts an interval as
  short as one minute; a longer one costs less.
- **What Purser shows:** your agent as not connected once five minutes pass
  without a check, so with a longer interval you see that most of the time.
  You can still send requests; they wait in the queue. One that no agent takes
  expires after seven days, unless you changed that in Purser's settings.

### Stop the checks

Ask Muse to delete the recurring task. New requests then wait in the queue
until you ask Muse to look. Revoking the token in Purser also ends Muse's
access, but delete the task too, because its runs count against your Muse
usage.

## Disconnect

- **In Muse:** **Settings**, **Connectors**, **Connected**, **Purser**,
  **Disconnect**. This removes Muse's use of the token. The connector Muse
  wrote stays saved; ask Muse to delete it if you want it gone, and delete
  the recurring task.
- **In Purser:** revoke the token under **Settings -> Agents & API**.
- **In Tailscale:** remove the `muse` machine, and disconnect **Tailscale**
  in Muse's connectors.

## If something fails

| Symptom | Cause | Fix |
| --- | --- | --- |
| Tailscale says `muse` cannot connect until approved | Device approval is on, as intended. | Give the machine `tag:muse`, then approve it. |
| Muse cannot reach the address, or the request times out | The device is not approved or not tagged, the grant is missing, or the address is not the `https://` tailnet name. | Check the machine and the grant in the admin console, and use the name [`tailscale serve status`](../tailscale/#put-purser-on-your-tailnet) prints. |
| Muse reports HTTP 421 `misdirected request` | The tailnet name is not in `PURSER_ALLOWED_HOSTS`. | Add it and restart Purser. The answer names the address Purser expected. |
| Muse reports HTTP 401 | The token is missing, mistyped, revoked or expired. | Create a new token and give it to Muse through the connector card. |
| Muse can reach other devices on your tailnet | A rule with `"src": ["*"]` covers its device too. | Change that rule: see step 3 of [Limit what Muse can reach](#limit-what-muse-can-reach). |
| Tailscale will not save the policy and names an address | The test found that Muse could reach an address in `deny`, or could not reach Purser. | Fix the rule: see steps 3 and 4 of [Limit what Muse can reach](#limit-what-muse-can-reach). |
| A certificate error on the tailnet address | HTTPS certificates are off for the tailnet, or not ready yet. | See [Use Purser over Tailscale](../tailscale/#if-something-fails). |
| A scheduled check waits for approval | The address was allowed for one task only. | Approve it with **Always allow this site**. |

## Related

- [Connect an agent](../connect-an-agent/#check-the-connection) explains how to check the connection.
- [Use Purser over Tailscale](../tailscale/): the address, and using it from
  your own devices and the Purser apps too.
- [Work with your agent in the Purser UI](../agent-ui/): asking from inside
  Purser.
