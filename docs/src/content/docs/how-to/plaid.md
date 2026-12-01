---
title: Link a brokerage with Plaid
draft: true
description: Bring your own Plaid keys, link a brokerage from a home network with Plaid's hosted page, bring in its investment transactions, repair a link that needs a new sign-in, remove one, and know what Plaid's Trial plan allows and what it bills.
---

SimpleFIN is Purser's default bank feed ([Connect banks with
SimpleFIN](../simplefin/)). Plaid is a second one you can turn on with your
own Plaid account. This version reads **investment accounts**: each linked
brokerage's holdings, value and cash, and its investment transactions (up to
24 months of buys, sales, dividends, fees and transfers). Past holdings
rebuilt from those transactions, bank and card accounts, and liabilities come
in later versions; the link already asks for those permissions, so you will
not need to link again.

Purser never sees a bank password. You sign in on Plaid's page or your bank's
own page, in your own browser. Purser needs no public address and no webhook:
it works from a home network.

## Before you start

- **US and Canada only.** Plaid's free Trial plan is for teams in the US and
  Canada.
- **Ten Items, for good.** On the Trial plan you can create ten Production
  **Items** (one Item is one sign-in at one institution). Removing an Item does
  **not** give it back, and a link you start can use an Item even if you do not
  finish it. Purser asks you to confirm before every new link and offers
  **Repair** instead whenever the institution is already linked.
- **Past the Trial**, Plaid's paid plans bill Investments per Item per month,
  even while an Item needs a new sign-in, and only removing the Item stops it.
  Plaid shows the price in its dashboard when you apply.

## Get your Plaid keys

1. Sign up at the [Plaid Dashboard](https://dashboard.plaid.com/). When Plaid
   asks how you will use it, describe a personal, self-hosted finance app for
   your own accounts.
2. Choose the **Trial** plan (or a paid plan).
3. Open **Developers -> Keys**. Copy your **client ID** and the **Production
   secret**. The **Sandbox secret** works with Plaid's test institutions if
   you want to try Purser first.
4. Some brokerages need extra approval from Plaid before they appear (Plaid's
   dashboard lists them). That approval is between you and Plaid.

## Enter the keys

In Purser, open **Settings -> Connections** and find the **Plaid** card. Enter
the client ID, the secret and the environment (**Production** for your real
accounts, **Sandbox** for Plaid's test institutions), then **Save** and
**Test these keys**. The test makes one free call; Plaid answers a wrong client
ID and a wrong secret the same way, so a failed test means "check both".

The keys are stored encrypted, never shown again, never logged and never sent
anywhere but Plaid. Only an administrator signed in to Purser's web app can
set them, test them or link anything: an API token of any scope, an agent's
included, cannot. One installation talks to one Plaid environment, and the
environment cannot change while a Plaid link exists.

## Link a brokerage

1. Select **Link a brokerage through Plaid**. Purser lists the institutions it
   has already linked: if yours is one of them, use **Repair** on it instead.
2. Confirm. Purser creates a Plaid link session and shows **Open Plaid**.
3. Open it in your browser, choose your institution and sign in on Plaid's or
   the institution's page. Choose the accounts to share.
4. Come back to Purser. It notices within a few seconds while the page is open,
   or within a minute if you closed it, and stores the link (its access token
   encrypted). The link page expires after 30 minutes. Any administrator
   signed in to Purser can open a link that is waiting, so it does not have to
   be the person who started it. Only one new link can wait at a time.
5. The institution's investment accounts appear under **not in Purser yet**.
   Map them as you would SimpleFIN accounts: Purser proposes **Brokerage**,
   since Plaid states the account type.

Each account shows the institution's name for it and, beside it, the last
characters of its account number as Plaid states them (for example
"Example IRA · ending 3C45"), so you can tell two accounts with the same name
apart while you map them. Those characters appear only there, on this page in
your own browser sign-in: they are never part of the account's name, the
proposed Purser name or path, or anything an API token or an agent reads.

After mapping, every scheduled sync brings the holdings and balances.

### Cash

Plaid lists an account's cash as a currency position beside its holdings.
Purser counts only that currency position as cash; a money-market or sweep
fund stays a holding, as the broker lists it. Purser keeps the account's cash
in step with the broker (the balance less the holdings) only when that figure
agrees with the cash Plaid reports, to the cent. When they disagree, Purser
posts nothing and **Settings -> Connections** shows the difference on the
account; the holdings and balance Plaid reports stay as they are. See
[Mark brokerage buys and sells](../brokerage-trades/) for the cash
adjustment.

When a holding has units that are not vested yet (an employer's match in a
retirement plan, say), Purser counts only the vested units, as for equity awards
entered in Purser. The account then reads below the broker's balance, Purser
posts no cash adjustment, and **Settings -> Connections** says so.

### How many Items have I used?

The Plaid card shows how many Items Purser has created in this environment,
removed ones included, and how many link sessions ended without finishing
after you reached your bank. It is an **estimate**: links made outside Purser
do not show, and no Plaid API reports the count. The Plaid Dashboard has the
real number.

## Investment transactions

Each sync also asks Plaid for the account's investment transactions and
archives every page before it imports anything:

- **Cash rows** land in the account's register with the amount Plaid states.
  A **buy** or **sell** is marked as a securities trade on an account whose
  holdings come from the feed (it moved cash into or out of the holdings, so
  it is neither spending nor income); you can change the mark like any
  category, and a categorize rule of yours comes first. Dividends, interest,
  deposits, fees and taxes land uncategorized, by their sign, for your rules
  and the transfer matcher as usual. Plaid reports a trade's fee separately;
  Purser keeps it beside the trade and never adds it to the amount.
- **Share movements** (buys, sales, transfers in and out, splits) are kept as
  Plaid stated them, as soon as they arrive, even while the account's cash
  transactions wait. A later version uses them to rebuild the account's past
  holdings; nothing in this version values them.
- **Nothing is counted twice.** Each row is identified by Plaid's own id, so
  repeated syncs, the full re-pulls below and an archive replay add nothing.

### History arrives late

Right after you link, Plaid may send only recent transactions and gather the
rest in the background. Plaid announces the rest only by a webhook, which a
home install cannot receive, so for the first seven days after linking (and
after you map another account of the link) every sync asks for the whole
24-month window; after that, the last month or so. While Plaid is still
gathering it, **Settings -> Connections** and `feed_status` say the history
is still arriving. Purser never says a history is complete: it only knows
what Plaid has sent so far.

A sync imports a window only when every page of it came; if the paging stops
part way (Plaid asks Purser to slow down, say), nothing of that window is
imported and the next sync asks again.

### Your balance today does not move

Before its transactions arrive, a linked account's cash is kept in step with
the broker by balance adjustments ([Mark brokerage buys and
sells](../brokerage-trades/)). When they arrive, Purser takes those
adjustments back and posts one **Opening cash** entry dated before the first
transaction: the broker's cash (the balance less the holdings) less every
transaction up to that day. So the account's balance today stays what the
broker says, and past days read from the transactions. When older
transactions arrive later, or you void one, the opening cash moves by
exactly their amount, and today's balance still does not. The same happens to
a transaction you enter by hand on such an account and date on or before the
opening cash's day: the opening cash absorbs it at the next sync, so it
changes past days only. (This is for an opening cash set from the broker's
figure; see below for one set while the balance adjustment is off.)

Purser sets the opening cash only from a sync whose figures it trusts: the
same test as the balance adjustment, so the balance less the holdings must
agree with the cash Plaid reports. Until a sync passes it, that account's
cash transactions **wait**; its share movements are recorded all the same.
Nothing is lost while they wait: when they land, every transaction Plaid sent
for the account since you linked it lands with them, from Purser's archive,
however long ago it arrived. Where you see it:

- **Settings -> Connections** and `feed_status` say why on the account (for
  example `cash_mismatch`).
- When you can do something about it (`cash_mismatch`, `reconciled`, an
  unpriced holding), **Needs attention -> Bank connections** lists the link
  too, until the transactions land.
- When only the institution can change it (units not vested yet, another
  currency), it is a standing note on the account, not a Needs attention
  item.

If Plaid's figures for an account never agree, turn the account's balance
adjustment off ("Keep cash in step with the broker's balance" in its
settings). Its transactions then land at the next sync without moving today's
balance: the opening cash is set once from the account's cash in Purser as it
stands, instead of the broker's figure. From then on the account works like
any account without balance adjustments: a transaction that arrives later, or
one you void, moves its balance. Watch for one thing: a retirement plan whose
contributions arrive only as buys, with no deposit beside them, drifts
negative by each buy from then on, unless a paycheck split sends the
contribution's other side to the account (a `[Account]` line).

An account whose holdings you enter in Purser takes Plaid's cash transactions
only from the day the link first reached it (its **feed start**), because
what came before is what you entered yourself; it records no share
movements, since your own buys and sales are its trades. Move the feed start
earlier in the account's settings to take older transactions on purpose:
they come in at once from what Purser has archived (moving it later removes
nothing). Switch the account back to holdings from the feed and Purser drops
the feed start it set itself, so the account takes its whole history like any
linked account, without counting twice what it already took. A
buy Purser already recorded takes over the broker's copy of its cash, as with
any feed.

### Cancellations and unusual rows

When Plaid cancels a transaction, Purser applies the cancellation only when
the transaction it names is found and the amounts agree: then neither counts.
Otherwise the cancellation is held, its cash too, and **Needs attention ->
Bank connections** lists the link. On **Settings -> Connections**, the
account lists what is held: for a cancellation, choose the transaction it
cancels (then neither counts and its cash lands), or accept it as cash only
(its cash lands as Plaid sent it). Share movements Plaid sends without a type
or a security, or a buy or sale whose cash runs the wrong way, are held the
same way: look at them at the broker and mark them seen. A choice is recorded
for good, but you can change it: **Change** beside a resolved item records a
new choice in its place, and nothing in the register moves. A row with nothing to record (no cash, no shares) is
skipped and counted in the sync's result, and cash in another currency than
the account's is not booked and shows as a note on the account. So does a
transaction with a field Purser cannot read (text far too long, a number it
cannot store): it is skipped on its own, the rest of the history imports, and
the account shows how many were skipped.

### When the history is too large

One sync reads at most 20,000 investment transactions (40 pages of 500). An
account with more in 24 months, or a sync Plaid asks to slow down part way,
gets an answer that is not whole: nothing of that window is imported, the
link reads "history may still be arriving", and Purser tries again after an
hour, then after two, four and so on up to once a week, instead of on every
sync.

## When the holdings do not come

Sometimes Plaid answers without the holdings: right after linking while
Plaid is still gathering the history, or while the institution is down. The
link then shows that ("history still arriving", or the institution
unavailable), its accounts stay listed and are marked as not updated, and
nothing is posted or adjusted from that sync. If the outage lasts, the
accounts go stale as any feed account does, and **Needs attention -> Bank
connections** lists the link with nothing to do yet in Purser.

## Repair a link

When an institution needs you to sign in again (a changed password, new
security questions, an expired consent), Purser shows the link under **Needs
attention -> Bank connections** and on **Settings -> Connections** with a
**Repair** button. Repair opens Plaid's page for that same link: sign in, and
the link continues with the same accounts and history. A repair never uses a
new Item.

Some problems need you at the institution first (a locked sign-in, a required
password change): do that, then Repair. If Plaid says the link no longer
exists (it was removed outside Purser), it cannot be repaired: linking the
institution again uses a new Item.

## Remove a link

**Remove from Plaid** on the link's card asks you to confirm, then tells Plaid
to delete the Item. Its accounts keep their history in Purser and stop
syncing (they are unmapped, as when you close an account), and the link stays
in Purser's count.

- On a **paid** plan, removing is the only way to stop the Item's monthly
  charge.
- On the **Trial** plan, removing does **not** give the Item back.

Before you delete a Purser installation, remove its Plaid links first:
without the database and its key the access tokens are gone, and a paid plan
keeps billing ([Back up and restore](../backup-restore/)).

## Rotate the access tokens

If you think a copy of the database leaked, **Rotate access token** on a
link's card, or `purser admin rotate-plaid-tokens` on the host for every link
([CLI reference](../../reference/cli/)), makes Plaid issue a new token; the old
one stops working at once. Purser stores the new token straight away; in the
rare case it cannot (the database failed at that moment), it says so and logs
the link's Item id: remove that Item in the Plaid Dashboard and link the
institution again, because Repair needs a working token. Rotate the Plaid secret itself in the Plaid
Dashboard and enter it again in Purser.

## What Purser calls

Each sync asks Plaid about the Item once (`/item/get`) and then for the
holdings (`/investments/holdings/get`) and every page of the investment
transactions (`/investments/transactions/get`); when the holdings do not come
it lists the accounts instead (`/accounts/get`, not billed). Plaid's
documentation lists holdings and investment transactions as subscription
products on its paid plans (billed per Item per month, not per call), so
Purser's repeated full-window pulls cost nothing extra there; what your plan
actually bills is shown in the Plaid Dashboard, which is the authority. It
archives the answers
before it imports anything, with any key or token an answer echoes replaced. Purser never calls Plaid's billed-per-call endpoints (on-demand
refresh, real-time balance). If Plaid says to slow down, the sync waits for
the next scheduled run.

A link syncs at most 24 times in 24 hours, as a SimpleFIN connection fetches,
and a sync that failed counts too (it called Plaid all the same); a sync
asked for past that is refused without calling Plaid. An answer Purser
cannot read (a page that is not Plaid's data, a malformed error, a number too
large to store, text a database cannot hold such as a NUL character, an
answer nested deeper than any Plaid sends) fails the sync like a refusal: the
link shows the error, nothing from that answer is kept, and the next sync
tries again. For the investment transactions the rule is narrower: an
unreadable page costs only that sync's history (the holdings and balances of
the same sync still land, the history reads as possibly still arriving, and
Purser waits an hour, doubling up to a week, before asking again), and an
unreadable transaction (one of those fields, or a date before 1900 or after
2100) is skipped alone. Should anything else go wrong while Purser imports an
answer, the sync fails the same way: nothing from the answer is kept, the
history waits before it is asked again, and the server log has the details.
After three tries in a row whose history did not come whole or could not be
imported, the link appears in **Needs attention** until a whole history
arrives.
A security Plaid names with no ticker and no name shows as `UNKNOWN` and a
short tag, never Plaid's id for it. The client ID
and secret must be printable ASCII characters (Plaid's are).

## For agents

An agent reads how links stand with `feed_status` (each login's `provider`,
`action: repair` when a Plaid link needs a new sign-in, `action:
check_history` and `history_pending` for its investment history, and an
account's `history_waiting` reason) and `needs_attention` (the **Bank
connections** type). It sees each account by the institution's name for it,
never by the last characters of its account number. It tells the person; it
never starts a link, a repair or a removal, and it never asks for a bank
password, because none passes through Purser.
