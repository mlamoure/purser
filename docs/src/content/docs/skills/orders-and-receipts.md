---
title: Categorize purchases with orders and receipts
description: Use order history to categorize purchases across accounts, split charges by item and account for returns, points and gift cards.
---

The **orders and receipts** skill turns a merchant name into categories
for the things you bought. [Categorize your Amazon purchases](../../how-to/amazon-orders/)
walks through this same skill using signed-in order history across multiple
Amazon logins and cards.

## Try it

```text
Use my Amazon order history to categorize May's charges and refunds
across my cards. Show the items and categories for each payment.
Flag anything uncertain and wait for me before editing.
```

If your agent can use a browser, you can authorize it to read a store
account you've signed in to yourself. Check which account is open and
agree on any others to include. Keep passwords and verification codes
private. Purser saves neither your retailer login nor your receipts. This is a one-time
comparison.

## Two Amazon shipments and a return

A $100 order ships in two parts. The receipt shows a $10 gift card
applied to the second shipment. A later return goes back to the card.

| Store record | Posted on the card | Suggested categories |
| --- | --- | --- |
| First shipment | $60 charge | $40 Groceries and $20 Household |
| Second shipment | $30 charge | $30 Clothing |
| Returned household item | $20 credit | $20 back to Household |

> **You** — Which charges can you explain from these receipts?
>
> **Agent** — The shipment details confirm both charges on one card.
> There's another $30 charge on your other card. I can't match it
> from these receipts. Should I apply just the confirmed matches?
>
> **You** — Categorize the two confirmed charges and the refund. Leave the
> other $30 alone.
>
> **Agent** — I checked the saved categories and amounts. The first
> split was already right. I updated the second charge and the refund.

Keep gift cards separate from card spending. If you track the gift
balance in Purser, check its register too. A return paid only in store
credit leaves nothing to match on your card.

## Choose how to count points

Suppose a $50 purchase costs $40 on your card after redeeming $10 in
points. You can count $40 of spending, or show $50 of spending and
$10 of rewards income in the same split. Check for a separate rewards
credit first so the redemption counts once.

## Check the result

**Read** access is enough to compare purchases. Saving categories or
[splitting a charge](../splits-and-paychecks/) needs **write**.
Ask your agent to verify each edited transaction against the original
account, currency and amount. A repeat comparison with the same receipts
and choices should make no changes. For pending charges, check again
after they post.

[Follow the Amazon walkthrough](../../how-to/amazon-orders/) · [Browse the agent skills](../../how-to/agent-skills/).
