---
title: Find a missing investment value
description: Compare a brokerage statement with Purser, check the share count and fill in a missing price when the statement supports it.
---

A fund can appear in **Investments** with a share count and no market
value. Until it has a value, it contributes nothing to net worth.
Start by checking the source of the holding and its price.

## Try it

```text
Compare my retirement account with this statement. Check the
date, share counts and missing prices. Tell me what's left out
of net worth before changing anything.
```

## A fund without a price

> **Agent** — The feed and the statement both show 100 shares of
> the plan fund. The feed gave a ticker but no value. The statement
> shows a June 30 closing price of $20 per share.
>
> **You** — Record that closing price and check the holding again.
>
> **Agent** — The June 30 value is $2,000. The share count is unchanged.

**Read** access covers the comparison. Recording a price needs **write**.
Check that the figure is the price of one share. If the feed supplies
only a description where the ticker should be, your agent can't use
a manual price to value that holding.

## Check where the shares come from

For holdings supplied by a feed, recording a purchase again could double
count it. Ask about [marking a securities trade](../../how-to/brokerage-trades/).
If you [enter holdings in Purser](../../how-to/manual-holdings/), your
agent can instead help record purchases, sales and
[tax lots](../../how-to/lots-and-awards/).

[Browse the agent skills](../../how-to/agent-skills/).
