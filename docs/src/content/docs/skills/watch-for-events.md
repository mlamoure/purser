---
title: Get a message when a payment arrives
description: Ask your agent to watch for a particular deposit, check who sent it and stop after one notification.
---

Purser records events. Your agent's platform needs a way to check for
them in the background and send you a message. A chat that runs only
when you open it can check on request.

## Try it

```text
Tell me once when my travel reimbursement of about $300 from
work posts to checking. Verify the payer first. Tell me how
you'll check and stop watching after it arrives.
```

## Check the delivery plan

> **Agent** — I can check hourly for new deposits. I'll look up the
> payer on each likely match. Should I tell you if the amount differs?
>
> **You** — Yes, tell me the actual amount.
>
> **Agent** — Your employer's $280 travel reimbursement posted to
> checking. I've stopped the hourly check.

A standard payment event leaves out the payee. Checking the transaction
helps your agent skip an unrelated deposit for the same amount. A
scheduled check can only alert you when it next runs.

## Manage the watch

**Read** access is enough to poll for events. If your platform uses
event subscriptions, an administrator may need to allow its delivery
address under **Settings → Agents & API → Events**. Check the address
before allowing it. End subscriptions there, or stop a scheduled check
in your agent's platform.

See [event delivery options](../../how-to/watch-for-events/),
[set a budget target](../budgets/) or
[browse the agent skills](../../how-to/agent-skills/).
