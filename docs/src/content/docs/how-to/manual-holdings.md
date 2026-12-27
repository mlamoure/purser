---
title: Enter holdings in Purser
description: Enter what a brokerage account holds when SimpleFIN sends its cash but no holdings, keep those positions priced with Market data, and see how they reach balances and net worth.
---

Some brokerages send an account's cash through SimpleFIN but no holdings. An
employee stock plan is the usual case: the shares sit at the broker, the feed
shows only the cash that leaves. Without holdings, the account reports its cash
alone and net worth leaves the shares out.

Purser can hold such an account's holdings itself. You (or your agent)
enter what the account holds, Market data prices it every day, and the value
reaches the account's balance and net worth exactly like a feed snapshot would.

An account whose holdings come from the feed needs none of this: its buy and
sell rows are marked as securities trades instead, and its cash is kept in step
with the broker's balance after each sync (see
[Mark brokerage buys and sells](../../how-to/brokerage-trades/)). On an account whose holdings
are entered in Purser, record the trade and link its bank row; marking a row there is
refused.

## Switch the account to manual holdings

An account's holdings come from one source at a time: the feed (the default) or
positions entered in Purser. An admin switches a brokerage account, once:

```bash
curl -X PATCH https://purser.example.com/accounts/<id> \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"holdings_source": "manual"}'
```

In the Purser UI the switch is **Holdings…** under **Account options** on the
account page (admins only).

A brokerage account that has no feed yet can start this way: create it with
`"holdings_source": "manual"` (`POST /accounts`, write scope) and enter its
positions at once, in one request and one audit row:

```bash
curl -X POST https://purser.example.com/accounts \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name": "Example Stock Plan", "type": "brokerage", "path": "assets.stock_plan",
       "holdings_source": "manual", "investment_kind": "stock_plan"}'
```

- The feed keeps importing the account's **cash** transactions. It stops
  recording **holdings** for it: those rows are counted as
  `holdings_skipped_manual` in the sync result, and they stay in the archived
  fetch.
- Feed snapshots recorded before the switch stay as history. The first
  snapshot of holdings entered in Purser is dated the day after the last feed one, so no date
  mixes the two sources.
- Switching back to `feed` needs the account to be mapped to a feed account
  (a 422 otherwise) and changes no snapshot: the holdings entered in Purser stay
  in effect, so the account keeps its value, until the first sync after the
  switch ends the manual period. From that sync's date the account
  holds what the feed reports, and a position the feed does not report ends
  there (all of them, for a feed that sends only cash). The sync result counts
  what it ended (`manual_period_tombstones`), and the audit log records it as
  `account.manual_period_end`. The history entered in Purser before stays, and so
  do your positions and their events. Until the account is switched to manual
  again Purser records no purchase, sale, count or transfer there; you can
  still record a stock split and import or edit lots. Unmapping or closing the account before that sync
  ends the period the same day; remapping it onto another feed account does
  not (that mapping's first sync ends it). If no sync of the account arrives
  for the price staleness threshold (7 days by default), the daily price job
  reports it once (`holding.period_open`, and a `whats_new` line): the
  holdings entered in Purser are still counted, unpriced by anything new, so check
  the connection or the account's mapping.

Only brokerage accounts take a holdings source.

## Record what the account holds

"I hold 412.5 shares of ACME as of 2026-10-14" is one call. From an agent:

```text
record_position(account="assets.plan", symbol="ACME",
                quantity="412.5", as_of="2026-10-14",
                source_note="broker holdings page, 2026-10-14")
```

Over REST, open the position with its opening quantity:

```bash
curl -X POST https://purser.example.com/accounts/<id>/positions \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"symbol": "ACME", "quantity": "412.5", "as_of": "2026-10-14"}'
```

In the Purser UI, the account page gains a **Positions** tab with
**+ position**, and each row's **⋯** menu offers **Set quantity…**, **Record
buy…**, **Record split…** and, for a position that holds nothing, **Close**.

- `quantity` is a decimal string, up to 10 places (a coin's eight fit; see
  [Track cryptocurrency](../crypto/)). REST answers give a stored figure at
  its ten places (`"412.5000000000"`); trailing zeros mean nothing.
  `cost_basis` (optional) is the
  TOTAL basis of that quantity; with it, positions report an unrealized gain.
  Left out, a re-count of the same number of shares keeps the basis, a
  changed count makes it unknown, and zero shares have a basis of zero. The
  **Set quantity** editor sends a basis only when you type one; the field
  shows the current basis as a hint.
- `as_of` is today or earlier. A backdated quantity re-values history from that
  date, and net worth heals by itself.
- Writes need **write** scope. A position has no draft state: a record is
  final, and a correction is a new event.

Years of history at once: a Quicken for Mac data file knows what every
investment account held on each day and what it was worth.
[Move from Quicken for Mac](../move-from-quicken-mac/#investment-accounts)
records it as positions and prices like the ones on this page.

## Buys, sells and corrections

A position's history is a list of events:

| Event | Means |
| --- | --- |
| `set_quantity` | The account holds exactly this many shares on that date. |
| `buy` | It gained this many shares; with a `price`, the cost basis grows by quantity × price + fees. With `funded_from: "cash"` its cost also leaves the account's cash (below). |
| `sell` | It lost this many shares; the basis drops at average cost. Its proceeds land on the account's cash unless `proceeds_to` is `"none"` (below). |
| `split` | A stock split: every share becomes `split_numerator` / `split_denominator` shares on its effective date, with the same total basis ([below](#record-a-stock-split)). |

```bash
curl -X POST https://purser.example.com/positions/<position id>/events \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"kind": "sell", "occurred_on": "2026-10-01", "quantity": "20", "price": "101.25"}'
```

Every write is checked against the whole history: a backdated sell that would
leave the position below zero on any later date is refused (422), naming that
date. An event dated in the future is refused too; record it once it has
happened.

Events are never edited. To correct one, reverse it
(`POST /position-events/<id>/reverse`) and record the right one with
`"replaces": "<id>"` (same date). The correction then takes the reversed
event's place in that day. Without `replaces`, a new event goes after every
event already recorded that day: re-recording an opening count after a buy on
the same day would apply the count last and drop the buy. A position
that holds nothing can be closed (`PATCH /positions/<id>` with
`{"closed": true}`, or **Close** on its row under **Edit positions**); a closed
position is read-only history. A position that holds nothing is not fetched,
flagged stale or listed in the price status even before you close it. A new position
in the same symbol starts after the closed one's last date (an earlier date
is refused, 409), so the same shares are never counted twice.

### Correct a closed position

A position's last sale usually leaves it at zero, and once it is closed its
events can no longer be reversed. To correct it:

1. Reopen it: `PATCH /positions/<id>` with `{"closed": false}`, or
   `reopen_position(position_id)` from an agent (`record_sale` answers with the
   `position_id`, and the "position is closed" refusal names it).
2. Reverse the wrong event (`POST /position-events/<id>/reverse`, or
   `reverse_position_event(event_id)` from an agent); a sale's cash is undone
   with it.
3. Record the right event.
4. Close it again (`{"closed": true}`).

The reopen is refused (409) while another position in the same symbol is open
on the account, or when a later position in the symbol exists: its history
follows this one's, so correct that one instead.

## Load a history in one call

A broker's history of one holding (years of purchases, sales, counts, splits
and vests) goes in with one call, all or nothing:
`POST /positions/<id>/events/batch` with `events`, a list of what
`POST /positions/<id>/events` takes, or `record_position_events(account, symbol,
events)` from an agent. Record a vest of an award with `award` (its id or
grant reference) and, when the award has two vests on that date, `ordinal`:
the award's vest is then marked vested. A `vest` event without `award` adds
the shares and their lot but leaves the award's schedule as it was.

- Events are applied in date order; events of one day keep the order you list
  them in, so put a purchase before the sale it funds.
- Each event moves its cash as a single call would, including the check that
  the account does not already show that cash.
- The rules over the whole history (never below zero, the lots, linked
  purchases) are checked once, after the last event. So a purchase and the
  sale that emptied it can be loaded behind a lot list you captured earlier.
- The default is a dry run: it writes nothing and answers the counts, the
  first refusal (`refused`, with the index of the event it names) and a
  `plan_hash`. Commit with `"dry_run": false` and `"expect_hash"` set to that
  hash; if the position changed in between, the commit is refused with
  `preview_stale` and the new hash.
- A refused commit writes nothing; its answer names the event (`detail.item`).
- Sending the exact same batch again answers the first commit (`retry`) and
  writes nothing, even after you reversed its events. To record the same
  events again on purpose, change `note`.
- `detail_offset` returns the per-event detail (event ids), 50 at a time.

```json
{
  "events": [
    {"kind": "buy", "occurred_on": "2025-02-05", "quantity": "30", "price": "50.00"},
    {"kind": "sell", "occurred_on": "2025-09-01", "quantity": "30", "price": "55.00",
     "proceeds_to": "none", "lot_method": "fifo"}
  ],
  "note": "history from the broker's statements"
}
```

The batch works on an account whose holdings are entered in Purser. Committed
batches are listed by `GET /accounts/<id>/captures?kind=events`.

## Record a stock split

When a stock splits, record a `split` event with its ratio, as new shares for
old, dated on the effective date: the first day the shares trade split. A
2-for-1 forward split is `2` for `1`; a 1-for-10 reverse split is `1` for `10`.

```bash
curl -X POST https://purser.example.com/positions/<position id>/events \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"kind": "split", "occurred_on": "2026-06-10", "split_numerator": 2, "split_denominator": 1}'
```

In the Purser UI, use **Record split…** in the position's **⋯** menu under **Edit
positions**. An agent calls
`record_split(account, symbol, ratio="2:1", effective_date="2026-06-10")`.

- **Shares.** Every share held the day before becomes that many shares, at
  the start of the effective date: 40 shares in a 2-for-1 split become 80.
  The result is rounded to six decimal places. Other events dated that day
  are in post-split shares.
- **Basis.** The total cost basis stays the same, so the basis per share is
  divided by the ratio. If you track tax lots, every lot keeps its own total
  basis, acquisition date and holding period. The lots of a position whose
  shares are all in lots still hold exactly what the position holds. A lot's
  `quantity` and `basis_per_share` stay as acquired, and its remaining
  shares are shown in today's shares.
- **Value.** Closes from the provider are stored as published, not
  adjusted for later splits. A close dated before the split, such as the
  previous trading day's close before the effective date's close arrives,
  is divided by the ratio. So the position's value does not jump or dip on
  the effective date.

### Cash in lieu of a fractional share

A reverse split often leaves a fraction of a share, and many brokers pay
cash for it. Give that amount as `cash_in_lieu`, in cents. Purser then
records the fraction as a sale whose proceeds are exactly that cash, together
with the split: 25 shares in a 1-for-10 split become 2.5 shares, and the
0.5 share is sold for the cash.

```json
{"kind": "split", "occurred_on": "2026-06-10", "split_numerator": 1, "split_denominator": 10,
 "cash_in_lieu": "18.40", "lot_method": "fifo"}
```

The cash works like any sale's ([below](#sales-and-purchases-move-cash)). It
lands on the account's cash against `equity.securities`. If the account
already shows that cash, the call is refused, and you can link the broker's
row with `transaction_id` or override with `force_cash`. `settle_on` posts
the cash later. A position that tracks lots draws the fraction from the lots
named (`lot_method` or `lots`), or by the account's method when every share
is in a lot, and the realized gain is the cash less
that fraction's share of the basis. A split that leaves a whole number of
shares has no fraction, so `cash_in_lieu` is refused.

### Undo a wrong split

Reverse the split (`POST /position-events/<split id>/reverse`, or
`reverse_position_event(event_id)` from an agent). The shares, the lots'
shares and basis, and any cash in lieu come back exactly as they were before
the split. The cash-in-lieu sale is reversed with its split and never on its
own. Then record the right split. A split is refused on a position that held
nothing the day before, and only one split per position can take effect on
one day.

## Sales and purchases move cash

A sale puts its net proceeds (quantity x price - fees, rounded to the cent) on
the account on the trade date, the day its shares leave the holdings, so net
worth does not dip in between. To post the cash on a later settlement date
instead, give `settle_on` (`settle_date` from an agent). From an agent,
`record_sale` records it; check first with `dry_run=true`, which answers with
the shares before and after, the cash and its date, and writes nothing:

```text
record_sale(account="assets.plan", symbol="ACME", quantity="20",
            price="101.25", trade_date="2026-10-01", fees="4.95",
            dry_run=true)
```

Then the same call without `dry_run`. Over REST, record a `sell` event on the
position:

```bash
curl -X POST https://purser.example.com/positions/<position id>/events \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"kind": "sell", "occurred_on": "2026-10-01", "quantity": "20",
       "price": "101.25", "fees": "4.95"}'
```

- The cash is one ordinary transaction, posted, booked against the system
  account `equity.securities`. That account is not a category: the proceeds
  never count as income or spending, and net worth does not move: by default
  the cash posts on the trade date, the day the shares leave the holdings. (A
  later `settle_on`, or a linked bank row dated after the trade, leaves net
  worth short by the sale's value until that date; see below.) The register
  shows it as **Securities trade**.
- `proceeds_to: "none"` records a sale without cash, such as shares withheld
  for tax.
- Trade cash is in US dollars only (`equity.securities` is a USD account, and
  Purser keeps one currency per transaction). On an account in another
  currency, a trade that would move cash is refused: record it with
  `proceeds_to: "none"` or `funded_from: "none"`.
- A buy takes its cost (quantity x price + fees, rounded to the cent) off the
  account only with `funded_from: "cash"`. By default a buy moves no cash:
  plan purchases are usually funded by payroll, from outside the account.
  Over MCP, `record_buy(account, symbol, quantity, price, trade_date,
  funded_from="cash")` records one; the first buy of a symbol opens its
  position. On a position that tracks lots, a purchase whose lot you already
  captured links that lot instead of opening a second one
  ([Record a purchase against a captured lot](../../how-to/lots-and-awards/#record-a-purchase-against-a-captured-lot)).

### When the account already shows the cash

Many brokers send the sale's cash through the feed ("SOLD ..."). Purser looks
for a row of exactly that amount on the account, pending or posted, with one
other leg, a category (so not a transfer or a split), dated from the trade to
five days after settlement (`settle_on`, or the next business day when you give
none). When it finds one, the sale is refused with
`cash_already_recorded` (a 409 over REST, a tool error led by that code from
`record_sale`), naming the row, so the cash is never counted twice; a
`record_sale` dry run reports the row as `already_recorded`. If the row is still
pending, record the sale after the bank posts it and link the posted row. If
that row is the sale's cash, link it (`transaction_id="<the row>"` on `record_sale`, or over
REST):

```bash
curl -X POST https://purser.example.com/positions/<position id>/events \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"kind": "sell", "occurred_on": "2026-10-01", "quantity": "20",
       "price": "101.25", "transaction_id": "<the row the 409 named>"}'
```

which re-books that row to `equity.securities` as the sale's cash (the row is
corrected through a reversal pair; its amount and date stay the bank's, and
the sale settles on that date). The shares still leave on the trade date; until
the bank's date the sale's cash counts as in transit (see below), so net worth
does not dip. A link takes only the row that holds exactly
this sale's cash: its net proceeds to the cent (so give the price, and the
fees that produced the bank's figure), dated from the trade to five days after
the next business day (`settle_on` does not widen a link's window), and matched
to no bill. Any other row is refused (422). When the row's bank line has a match
with a bill, the refusal names it: reject it if it is a proposal, unmatch it if
it is confirmed, then link.

If the row is a different payment that merely has the same amount, record the
sale again with `force_cash: true` (`force_cash=true` on `record_sale`):
Purser posts the sale's cash as well, and the trade's audit record notes the
override and the row it went past. `record_sale` names that row too, as
`cash_probe_overridden`, in its answer and in a dry run with `force_cash`.

A trade's cash moves only with its trade. Its row cannot be edited or
recategorized, merged into a transfer or matched to a bill, and neither can
the bank row a trade linked. Reversing the sale undoes the cash too, the way
every posted row is corrected (a reversal and its replacement): Purser's own
row is corrected to zero, so the register keeps it at 0.00 as the record of
the undo, and a linked row gets its old category back.

### When the broker's row arrives after the sale

If you record the sale before the broker's "SOLD" row reaches Purser, Purser
posts the cash itself. When the feed then delivers a row of exactly that
amount on the account, dated from the trade to five days after settlement
(the later of `settle_on` and the next business day), the import links it as
the sale's cash in place of Purser's own row, the same way `transaction_id`
links one: the cash is counted once, and the row keeps the bank's date and
description. Purser's row stays in the history as void, pointing at the
bank's row. The sync result counts these rows as `linked_trade_cash`. While
the broker's row is still pending it is not imported at all
(`skipped_trade_cash_pending`); the posted row takes over when the bank books
it. This works on every import, including an outage repair and a manual
refetch. Reversing the sale later gives the bank's row back the category it
was imported with, so the bank's money stays on the account as an ordinary
deposit.

A row outside that window, or of another amount, imports as an ordinary row.
If that leaves the cash counted twice, reverse the sale's event and record it
again with `transaction_id` naming the feed's row. On an account that has
"Feed balance is cash" on, the drift check shows such a gap.

### Cash in transit

The shares leave the holdings on the trade date, but the cash can land later:
on `settle_on` when you give a later date, or on the bank's date when the
cash is the broker's row. Until the cash lands, Purser counts it as in
transit: the position's holdings row carries it in its `market_value`, and
`list_holdings` and `GET /holdings` show it as `in_transit` (a sale's
proceeds positive, a cash-funded buy's cost negative). Net worth therefore
stays the same across a sale at the market price, on every day, including
weekends between a Friday trade and a Monday bank row. After a sale of every
share, the position still shows a zero-share line worth the cash until the
cash date. `unrealized_gain` covers the shares only. The cash counts once:
until it lands, the account's cash line on the Holdings tab leaves it out and
the line carries it. When the shares left after a sale have no price, the line
still counts its cash in transit; the unpriced shares count as nothing.

## Pay held for a purchase plan

In an employee stock purchase plan, each paycheck holds back a contribution,
but the money reaches the plan account only on the purchase date, when it
buys shares. Booked into the plan account's cash as it is held back, it makes
that cash disagree with the plan's statement by exactly the money waiting, and
a cash reconciliation would propose an adjustment that takes it away. Keep
the waiting money in an account of its own instead:

1. **Create an account for it**, of type `cash`, for example "Plan
   contributions" at `assets.plan-contributions`. It has no bank feed: its
   balance is what the employer holds for the next purchase.
2. **Split each paycheck** with an account line for the contribution (see
   [Split a transaction](../split-transactions/)). A paycheck that deposits
   1500.00 after holding back 500.00 is split into `income.salary` 2000.00
   and `[assets.plan-contributions]` -500.00.
3. **On the purchase date**, move the money and buy with it:
   - a transfer of the purchase amount from `assets.plan-contributions` to
     the plan account, dated the purchase date (in the register, or
     `POST /transactions/transfer`);
   - the buy, with `funded_from: "cash"` (`funded_from="cash"` on
     `record_buy`), so its cost comes out of the cash the transfer brought.

For two contributions of 500.00 and a purchase of 10 shares at 100.00:

```bash
curl -X POST https://purser.example.com/transactions/transfer \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"from_account": "assets.plan-contributions", "to_account": "assets.plan",
       "amount": "1000.00", "date": "2026-07-05", "status": "posted"}'

curl -X POST https://purser.example.com/positions/<position id>/events \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"kind": "buy", "occurred_on": "2026-07-05", "quantity": "10",
       "price": "100.00", "funded_from": "cash"}'
```

The transfer and the buy cancel in the plan account's cash, so it matches the
plan's statement before the purchase and after it, and a cash reconciliation
(`"component": "cash"`, see
[Reconcile an account](../reconcile-an-account/)) posts no adjustment. The
contributions account goes back to zero, or to what is already held for the
next purchase. If the plan's statement shows the contributions it holds, you
can reconcile that account to it too.

Net worth counts each contribution from its paycheck on, as the
contributions account's balance. On the purchase date the money becomes
shares: bought at the market price, net worth does not move. A plan that buys
below the market price gives you shares worth more than they cost, and net
worth rises by the difference on that date, as the position's unrealized gain.

## Check a cash sweep's balance

Some plan accounts reach SimpleFIN as a cash sweep: the feed's balance is the
sweep's cash, not the account's value. For such an account, an admin can turn
on **Feed balance is cash** (admin only: under **Account options ->
Holdings…** on the account page, or `PATCH /accounts/<id>` with
`{"feed_balance_is_cash": true}`). Each sync then compares the feed's balance
with the account's transactions, exactly as it does for a checking account,
and reports drift in **Settings -> Connections**, as `balance.drift` events and in
`whats_new`.

That is how a missing sale shows up: while the proceeds that funded the
disbursements are unrecorded, the account's transactions fall short of the
sweep's balance by exactly that much. Recording the sales closes the gap.

The setting needs manual holdings and turns off when the account goes back to
the feed. It is off by default because many brokers report the account's total
value as its balance.

## Prices

Each position is valued at the newest close for its symbol, from three
sources:

1. a close you record: `record_price(symbol, date, close)` or
   `POST /prices`;
2. the daily provider fetch, when a provider is configured;
3. a price implied by a feed snapshot of the same symbol in another account
   (its market value over its quantity).

The newest date wins. The order above only breaks a tie between closes of the
**same** date, so a close you recorded months ago never outlives newer ones.

A feed-implied price is dated by the day the bank was fetched, not the trading
session it reflects, so it ranks lower: it wins over a close you recorded or
the provider's only when that close is more than seven days older. And while
the bank keeps reporting the same value, the price keeps the date it first
appeared, so a bank whose value is frozen turns stale like any other price.

A position with no price at all adds **nothing** to the balance, and the
surfaces say so (`no_price` in `list_holdings`, "no price" in the UI). It is
never counted as zero. Neither does a position whose value at its close is too
large to store, which almost always means a mistyped share count: the
surfaces flag it as `value_out_of_range` ("check the share count" in the UI),
and recording a close does not change it; correct the count instead.

### Configure a provider

**Settings -> Market data** has two sections: **Stocks and funds** (the
provider, its API key, the fallback and the staleness threshold) and
**Crypto** (the crypto provider). Each has its own **Save**, and each states
the chosen provider's terms of use with a link to the provider's own page. Market data prices the holdings of every account that isn't
connected through SimpleFIN; SimpleFIN accounts are valued by the bank on
each sync. The page shows when the daily job last ran and runs next, and
names the symbols whose price is stale or missing. Every holding of every
brokerage account, with its price, is on the **Investments** page
(`GET /holdings/portfolio`; see [View your investments](#view-your-investments));
a price entered by hand is marked **manual price** (`manual_price`). The
settings:

- **Provider** (Stocks and funds): `none` (the default: no provider; enter
  closes by hand), `tiingo`, `eodhd` or `twelvedata`, all end-of-day closes
  with a free key from the provider's site. Tiingo covers US stocks, ETFs and mutual
  funds; [Tiingo's pricing page](https://www.tiingo.com/about/pricing) says
  its free plan is for your own personal use only. EODHD covers exchanges
  worldwide (`VOD.LSE`, `SHOP.TO`) and US mutual funds; its free key allows
  20 requests a day and one year of history, and a paid plan lifts both;
  [EODHD's terms](https://eodhd.com/financial-apis/terms-conditions) apply.
  Twelve Data covers US stocks, ETFs and mutual funds;
  [Twelve Data's terms](https://twelvedata.com/terms) apply. Its free key
  allows 8 requests a minute and 800 a day, and each symbol takes two
  requests a day (one for the close, one for dividends and splits), so Purser
  paces its requests and the first history of many symbols may fill over
  more than one daily run: every symbol's latest closes come first.
  London (`.LSE`) closes are in pence. The provider sees ticker symbols
  only, never share counts, accounts or values.
- **Provider** (Crypto): **Off** (`none`, the default) or **Coinbase**
  (`coinbase`), the daily closes of the symbols typed crypto. No key;
  Coinbase's [Market Data Terms](https://www.coinbase.com/legal/market_data)
  apply and allow personal use. **Test crypto prices** checks that Coinbase
  answers. Crypto symbols go only to Coinbase and never to the provider or
  the fallback; everything else never goes to Coinbase. See
  [Track cryptocurrency](../crypto/).
- **Fallback provider**: optional, the other provider, with its own key. A
  date range the provider does not know a ticker for, or fails to answer
  (a refused key, its daily limit), is asked of the fallback, and counts as
  answered once either provider answered it. A provider's not-found is no
  failure when a fallback is set; any other provider failure is still
  reported.
- **API key**: write-only and encrypted in Purser's database. There is no
  environment variable for it, and it never appears in a response or a log.
  A key with a space, a line break or a non-ASCII character is refused when
  you save it. A new key is tested before it is saved: Purser asks the
  provider for a few recent closes of one well-known symbol, and a key the
  provider refuses is not saved. **Test connection** tests the saved key the
  same way (`POST /prices/test`, admin; nothing is stored). A key goes only to
  the provider you entered it for: after you choose another provider, enter
  that provider's key. Swapping the provider and the fallback keeps each key
  with its own provider.
- **Stale after** (in Stocks and funds): a position whose newest close is
  older than this many days (default 7) is flagged `stale`, coins included.

The fetch runs daily at 06:40 UTC. It fetches every date your positions hold
shares (from a week before each position's first day, so a weekend start
gets the Friday close) that the provider has not answered yet, including
positions you have closed, and later only what is new. It also fetches, for
performance, every ticker a SimpleFIN account holds (over the dates it held
it), the benchmarks and the class ETFs a target mix needs; it asks for these after the symbols that value your
holdings today, so a provider's daily or hourly limit only ever delays them.
Besides the close, Purser keeps each day's total return as the provider
states it (from its split- and dividend-adjusted close), which performance
uses for a security's own return and for benchmarks. A request that
continues the closes already stored starts a week earlier, so its first day
has the day before it in the same answer; it is still one request. When the history
grows (you backdate an event, or another account held the symbol at another
time), the next run fetches the missing dates, wherever they fall. Dates the
provider has nothing for (before a symbol listed, a weekend) are asked for
once. **Fetch now** runs the same job on demand. One failing ticker, or one
failing date range, never blocks the others: it records a
`price.fetch_failed` event and the rest carry on.

Benchmarks are up to five symbols that investment performance is compared
with, the first the default: `SPY` unless you change the list in Settings,
Market data, **Benchmarks** (an admin; the presets are the S&P 500, the total
US market, the total world, US bonds and the Nasdaq-100, through `SPY`,
`VTI`, `VT`, `BND` and `QQQ`), set `PURSER_PRICE_BENCHMARKS`, or send
`PUT /config` `price_benchmarks` (a list). A fund such as `SPY`, `VTI`,
`VT`, `BND` or `QQQ` compares total return with total return; an index on
EODHD's `INDX` exchange (`GSPC.INDX`) has no dividends and is labelled
"price only". Benchmarks are fetched only while a provider is set, and
`GET /prices/status` lists them with their newest close.

**Your target mix** compares a scope with its own target mix (set on the
Allocation tab): one fund per asset class the target gives a share. Settings,
Market data, **Class ETFs** (an admin) sets the fund for each class: VTI for
US stocks, VXUS for international stocks, BND for bonds, BIL for cash and VNQ
for real estate unless you change them, none for commodities, crypto and other.
Clear a field to leave its class without one; **Restore defaults** brings the
five back. The price job fetches the funds of the classes a target weights, and
the status on the same page lists each one with its newest close. See
[Investment performance](../../explanation/performance/#your-target-mix-as-a-benchmark).

On EODHD, a symbol's history older than a year is asked after its last year,
and EODHD's refusal of it (the free plan serves one year) is remembered, so it
is not asked again every day. After upgrading to a plan with more history, ask
for it again by clearing the symbol's provider closes
(`DELETE /prices/symbols/{symbol}/provider-closes`; your own closes stay): the
next run fetches the whole history.

Tiingo spells share classes with a dash, so a position recorded as `BRK.B` is
fetched as `BRK-B`. EODHD adds the exchange: a bare ticker is a US listing
(`AAPL` is fetched as `AAPL.US`, `BRK.B` as `BRK-B.US`), and a symbol with
a longer suffix is taken as `TICKER.EXCHANGE` already (`VOD.LSE`).

### Symbol settings

**Symbol settings** on the same page (`PUT /prices/symbols/{symbol}`, write
scope; `GET /prices/symbols`) covers what a provider's own spelling cannot:

- **A ticker per provider**: the symbol as that provider spells it, such as
  `VOD.LSE` at EODHD for a position recorded as `VOD`, or the **Coinbase
  pair** `BTC-USD` for a coin recorded as `BITCOIN`. A crypto symbol shows
  the Coinbase pair in place of the Tiingo and EODHD tickers. Changing a ticker
  makes that provider ask for the symbol's dates again.
- **Type** (`kind`): **Stock or fund** (`security`, the default) or
  **Crypto** (`crypto`), also offered when you add a position. A crypto
  symbol is priced only from Coinbase, as its USD pair, and is marked
  **crypto** wherever holdings are listed; see
  [Track cryptocurrency](../crypto/). Changing the type removes the
  prices the old type's providers stored for the symbol (never the ones you
  entered), re-values its holdings, and makes the new provider ask for its
  dates.
- **Don't fetch prices for this symbol** (`skip_providers`): the symbol is
  never sent to a provider. Use it for a plan-only fund or a ticker no
  provider carries, so the daily job does not ask for it; enter its closes
  by hand as below.
- **Also remove the prices already fetched for it** (shown with the box
  above; `DELETE /prices/symbols/{symbol}/provider-closes`, write scope):
  deletes every close a provider stored for the symbol, say a listed
  security's that shares the ticker of a holding you price by hand. The
  closes you entered stay, and the holding is valued from them again.
  Without **Don't fetch prices for this symbol** the next fetch asks the
  provider for the symbol again, which is how a corrected ticker gets fresh
  closes.

The page shows when the daily job runs next only when the process serving it
runs the scheduler. With `PURSER_DISABLE_SCHEDULER` (an API process beside a
separate `purser worker`) the worker still runs the daily fetch, but the API
process cannot see the worker's schedule, so no next run is shown.

## Price a plan-only fund

Some plans' feeds send a fund they hold but cannot value: an employer
plan's collective trust, say, which no market-data provider prices. The
feed reports the shares with a market value of `0`, or with none at all, so
the position would add nothing to the balance. You do not need to enter that account's
holdings in Purser for it: record the fund's unit price, and Purser values the feed's row from
it on read.

```text
record_price(symbol="ACMEX", date="2026-10-16", close="23.4")
```

or over REST:

```bash
curl -X POST https://purser.example.com/prices \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"symbol": "ACMEX", "date": "2026-10-16", "close": "23.4"}'
```

- Record the price under the fund's ticker. The feed's symbol is matched
  the way Purser stores a ticker (spaces trimmed, upper case), so `acmex`
  in the feed takes the price recorded for `ACMEX`.
- A feed that sends a description instead of a ticker (`Stable Value
  Trust`, say) cannot be priced: no recorded price matches it. Such a
  position is flagged `unpriceable` (in `list_holdings`, `GET /holdings` and
  `whats_new`) and adds nothing; there is nothing to record for it.
- Any feed row of that symbol that holds shares with no value (`0` or none) is worth
  shares × the newest price dated on or before the row's date. A price you
  record wins over a provider's of the same date. The feed's stored row
  never changes, and a value the feed does send is never overridden.
- Recording a price for an earlier date re-values the account's history
  from that date; net worth heals by itself.
- Weekly is enough: the newest price carries forward, and once it is older
  than the staleness threshold (Settings, Market data) the fund is reported stale
  like a position entered in Purser: `stale` in `list_holdings`, a `price.stale`
  event, Settings -> Market data and `whats_new`'s `stale_prices`.
- Until a price exists, the position shows **no price** (`no_price` in
  `list_holdings`, `market_value` null), never a silent 0, and `whats_new`
  reports it once (`unpriced_holdings`).
- With a provider configured, the daily job asks it for the fund's ticker
  too: the close in effect on each such row's date. An ordinary fund or ETF
  the feed reports at 0 is then priced without typing anything. A ticker the
  provider does not know (a plan-only collective trust, say) is not an
  error: the run lists it under `not_covered`, and its price comes from the
  plan's site, recorded as above.

## View your investments

**Investments** in the sidebar shows every open brokerage account's newest
holdings, from the bank feed or entered in Purser, on its **Holdings** tab,
what they earned on its **Performance** tab, what they hold by asset
class on its **Allocation** tab, and the gains of your taxable accounts on
its **Tax** tab.

The **Holdings** tab opens with the total value, what it gained over the
period after the money you added, and a chart of the value beside a dashed
line, **Starting value plus money added**: the gap between the two is your
gain, labelled at the right edge. The period buttons (1M to All) choose the
period for this chart, the Performance columns and the Performance tab, and
are remembered in your browser.

- **Scope**: the button at the top right shows all accounts, or the accounts
  of one group (Brokerage, Retirement, Other) when you have more than one.
- **Group by**: **Account** lists each account under its group, with its kind,
  tax type, where its holdings come from (**From SimpleFIN** or the bank
  connection's other provider, or **Entered in Purser**), gain and total,
  then its holdings and cash; select an account's
  arrow to fold it. **Holding** lists each security once, summed across the
  accounts, and opens to the accounts that hold it, each with its share of
  the scope. **Tax type** does the same
  under Taxable, Tax-deferred and Tax-free. **Asset class** does the same
  under each class, then Unclassified: a fund that is a blend is listed under
  each of its classes with only its part ("54% of it"), and says where its
  mix came from, as on the Allocation tab; the Cash class ends with **Cash in
  your accounts**. The classes add up to the total.
- **Columns**: **Simple** shows shares, price, value, total gain and weight
  (a share of the account, or of the scope when grouped by holding). **Tax**
  shows shares, cost basis, value, and the gain of the shares held a year or
  less (short-term) and longer (long-term). The term comes from lots, so a
  holding without lots (one from the feed, say), or with shares outside every
  lot, shows it as unknown, never 0. **Performance** shows value, the money
  you added less withdrawals, the gain and your return over the period, and
  the points by which it beat or trailed the benchmark; an account's row
  covers the whole account, cash included. A dash means
  Purser cannot work the figure out; point at it to see why. **Customize…**
  builds your own set: see [Choose your columns](#choose-your-columns).
- **As of** re-values the table and the chart from your holdings on a past
  day.
- A holding with lots opens to them, in the same columns (under
  **Performance**, each lot's return since it was bought), then **Not in a
  lot**: shares outside every lot, whose gain is never guessed.
- **Find a holding** filters by symbol or name. The scope, grouping and
  column set are remembered in your browser.

Every total, subtotal, gain and weight comes from
`GET /holdings/portfolio` (read scope), which takes `group` (an account
group), `account` (one account, closed or not) and `group_by` (`account`,
`holding` or `tax_treatment`). Its `sections` carry each heading's accounts
and subtotal, and for `holding` and `tax_treatment` each security summed
across them; a line with open lots carries `short_term_gain` and
`long_term_gain`. With `period` (`1m` to `all`) each account, each line and
each summed security also carries `performance` (an account's covers its cash
too, as the breakdown by account does): its gain over the period, its return
with what the shares paid out to cash, what was added (`added`: for an
account the money added less withdrawals, for a holding what was put into it
less taken out, trades included), its basis (the starting value plus the money added) and the points against `benchmark` (the first configured
one by default; empty or `none` for no comparison), and the answer's `benchmark` says which one it is, its newest
close and why a comparison is empty (`no_provider`: no price provider set;
`pending`: not fetched yet; `no_closes`); see
[Investment performance](../../explanation/performance/).
`as_of` (a past day) values every account from its holdings on that day,
and lists the accounts open then: one closed later is listed, one whose
history in Purser starts later is not.

The **Performance** tab shows, for the scope and period:

- **Custom** sets a start and an end date. An end date alone shows the chosen
  period as of that day.
- **Compare with** lists the benchmarks shown (up to two); **Add** offers the
  others from Settings, Market data, then **Your target mix**, and the cross on
  a benchmark removes it. Your target mix names its funds and their shares,
  today's target applied to the whole period; a scope with no target says so,
  with a way to the Allocation tab, and a class in the target with no fund is
  named. It compares the whole scope: the rows of **Who did the work** show no
  points against it. A holding's page does not offer it.
- Three figures: **Your gain** (after the money you added), **Your return**
  (on the money you had invested) and the benchmark's return given the same
  deposits, with how many points better or worse you did.
- The chart: **Value** draws your value, each benchmark given the same
  deposits, and the dashed starting value plus money added; **Growth %**
  draws the time-weighted growth of your investments and of each benchmark.
- **Where the change came from**: the value at the start, accounts that
  joined or left tracking, money added less withdrawals, market gain,
  dividends and other income, fees, and the value at the end.
- **Who did the work**: the same figures by account, by holding (with a
  **Cash and other** row, so the rows add up to the account), by tax type or
  by asset class (the cash and everything else outside the holdings in the
  **Cash** row).

The figures come from `GET /investments/performance`; how they are worked
out is in [Investment performance](../../explanation/performance/).

The **Allocation** tab shows, for the scope on the **As of** day (the same
day as on Holdings) and over the period, what your holdings hold by asset class (see
[A security's asset mix](#a-securitys-asset-mix)):

- **Your asset mix**: one bar of the classes, then each class with its value,
  its share of the total and how many holdings are behind it. Select a class
  to see them: a fund that is a blend shows the part counted there ("54% of
  it"), and **From** says where its mix came from: **set by you**, **set by
  your agent**, **crypto** (a symbol you made crypto) or **account cash**.
  Negative account cash (margin, a trade not yet settled) is a negative Cash
  row and is left off the bar. With a target for the scope, the table also
  has **Target** and **Drift** and a target bar sits under the mix bar (see
  [Set a target mix](#set-a-target-mix)).
- **Unclassified**, when anything is: its value and share, **Classify** for
  the six largest, and **N more**, which opens the Unclassified row of the
  table, where each holding has **Classify**. **Have Agent classify them**
  (your agent's name) opens a change request with each of them as an item,
  for your agent to set each from the fund's fact sheet (see
  [Ask your agent](../agent-ui/)).
- **Classify** asks "What does it hold?": **All US stocks**, **All
  international stocks**, **All bonds** or **All cash** in one click, or **A
  blend…** with a share for each class, adding up to exactly 100%. The mix
  applies wherever the security is held. Select **set by you**, **set by your
  agent** or **crypto** to change it, and **Clear** to make it Unclassified
  again.
- **Where each class sits**: each class's value by tax type (Taxable,
  Tax-deferred, Tax-free) or by account group, and the part of the class held
  there. The choice is remembered in your browser.
- **Mix over time**: each class's share of your investments on each day of
  the period you choose with the period buttons, up to the **As of** day,
  with the shares at the end of the period beside it. Point at a day to see
  each class's value and share that day. Past days are counted with today's
  mixes: Purser keeps one mix per security, so a fund you reclassify is
  reclassified on every day. Negative account cash is listed on a day but not
  drawn. A day's figures come from a separate read from the table above, so
  a class can differ between the two by a cent.

The **Tax** tab covers the taxable accounts in the scope (an account's tax
type is under **Kind and tax type**). Accounts in the scope that are not
taxable are named on one line, **Left out**. The year buttons choose the year
of the sales and the dividends; what is not sold yet is always today's.

- **Sold in** the year: the gain of the year's sales, by term. Short-term is
  held a year or less; long-term only after the one-year anniversary.
- **Not sold yet**: what selling every lot today would realize, by term.
- **Dividends and interest**: the year's rows in the Dividends and Interest
  categories. Record a reinvested dividend as the dividend plus a buy paid
  from the account's cash. Rows with no category are counted, not added.
- **Losses you could use**: the lots worth less than they cost.
- **Turning long-term soon**: lots that turn long-term within 90 days, each
  with the day it does.
- **Not sold yet**: **By holding** lists each holding with its lots' cost,
  value and gain by term; open one to see its lots and its shares not in a
  lot. **By lot** lists every lot from the largest loss down, and **Losses
  only** the lots worth less than they cost. A holding row says when some of
  its shares are not in a lot or some lots have no cost or price; a holding
  with no lots offers **Import lots**. A line under the table names what the
  totals leave out.
- **Sold in** the year, the card: every lot sold, with its proceeds, cost,
  gain, term and the day it was bought, then totals by term. A sale recorded
  without lots shows its average cost and no term. The broker's wash-sale
  adjustment shows in its own column when there is one; Purser never works
  one out. An account whose holdings come from the feed lists its sales only
  once the broker's closed lots are imported: its line says when its lots
  were last imported, with **Import lots**.
- **Export CSV** downloads the year's sales in Form 8949 column order.

Purser estimates no tax: your broker's 1099-B is the record to file from.

A brokerage account's own page opens on the same **Holdings** tab, scoped to
that account, under its value chart: its securities, total gain and cash,
then the table, in any of the column sets ([your own](#choose-your-columns)
included), with **As of**. Its value
chart also draws the dashed **Starting value plus money added**, the gap
labelled with the gain. **Performance** is the Investments Performance tab
for that account, broken down by holding with a **Cash and other** row, or
by asset class.
**Allocation** is the Investments Allocation tab for that account, without
**Where each class sits**. **Tax**, on a taxable account only, is the
Investments Tax tab for that account. **Register** is the account's register. On an account whose holdings you
enter in Purser, **Edit positions** opens its positions.

Select a symbol to open the holding: its shares, value, cost basis and gain,
and the other accounts that hold the same security. Its **Performance** card
draws **Price**, **Growth %** (the security's own total return beside each
benchmark's) or **My value** over the period, with a ring on each day you
bought or sold, and shows the security's return, the benchmark's and how far
ahead or behind the security is, your gain on it (after what you put in;
point at it for what it paid out to cash) and your return since you first
held it. The page also lists the holding's lots (for a holding from the
feed, once its lots are imported), each with its unrealized gain, its total return and the benchmark's over the same days,
and, with equity awards, its vest schedule.

### Choose your columns

Beside **Simple**, **Performance** and **Tax**, the Holdings tab (on the
Investments page and an investment account's page) shows the column sets you
build, in the menu next to them: **Your sets**, or the name of your set on
screen. **New set…** in that menu starts a set with the columns on screen;
**Customize…** edits your set on screen.

- Give the set a name and tick two to eight columns: **Shares**, **Price**,
  **Price date**, **Value**, **Cost basis**, **Total gain**, **Total gain %**,
  **Weight**, **Short-term**, **Long-term**, **Lots**, and for the period
  chosen above the table **You added**, **Gain**, **Paid out**, **Your
  return** and the comparison with the benchmark. **Value** is in every set:
  the cash rows and the account rows show their figure there.
- The arrows beside a ticked column move it left or right in the table;
  the line under the list says where it went ("Shares moved to 2 of 5").
- **Save** adds the set after the built-in ones and shows it; **Delete**
  removes it and goes back to **Simple**.

Every column is a figure Purser already works out; a set only chooses and
orders them. A figure a row does not have shows a dash: a security summed
across accounts has no single price date, an account row no shares or
weight, a lot no price date or period figures (under **Your return** a lot
shows its return since it was bought). With a period column, an account's
row shows its own figures in the same columns, and the period buttons apply.
On a phone the table keeps **Value** and the first two of a set's **Total
gain**, **Your return**, **Short-term** and **Long-term** columns.

The sets are kept in this browser, up to 12, like the rest of the Holdings
choices: another browser or device starts with the built-in sets. Asking
your agent about a holding under your own set tells it the columns are
`custom`; the holding's figures are the same whatever columns are shown.

### A security's asset mix

A security's asset mix says what it holds: its share of US stocks,
international stocks, bonds, cash, real estate, commodities, crypto and
other, adding up to exactly 100%. It is for counting a holding's value by
asset class: a single stock is all one class, a target-date fund a blend.
Without one, a symbol you made crypto counts as crypto, an account's cash as
cash, and anything else as **Unclassified** until you or your agent set it;
Purser never guesses a mix.

- **Set it** with `PUT /investments/allocation/mix` (write scope), for
  example `{"symbol": "SYNTD", "mix": {"us_stocks": "54", "international_stocks":
  "36", "bonds": "9", "cash": "1"}}`. A class left out is 0; each share takes
  up to four decimal places. `"mix": null` clears it. An agent sets it with
  `set_symbol_settings(symbol, mix=...)`, and `{}` clears it.
- **One mix per security**: it applies wherever the security is held and to
  every date. No download replaces it.
- **A fund the bank names by a description** (a plan's collective trust with
  no ticker) takes a mix too: give the description as `symbol`.
- **A feed holding with neither a symbol nor a description** is stored as
  `UNKNOWN` (Plaid: `UNKNOWN #` and a tag). A mix set for `UNKNOWN` applies to
  every such holding in every account.
- **Read the mix** with `GET /investments/allocation` (read scope; `account`,
  `group` or `tax_treatment` for a scope, `as_of` for a past day): the total,
  which is the Holdings total for the same scope and day, each class's value and
  share with the holdings behind it, what is unclassified, and where each class
  sits by tax type and by account group. An agent reads it with `asset_mix`.
- **Read the mix over time** with `GET /investments/allocation/history`
  (read scope; the same scopes, and `period` or `start` and `end`): on the
  Performance chart's days, each class's value and share, adding up to that
  day's value. Each day counts the holdings held that day in the accounts
  tracked that day, classified by **today's** mixes: one mix is kept per
  security, so changing a fund's mix changes its past days too. An agent
  reads every day through `asset_mix`'s `series_uri`.

### Set a target mix

A target mix is your own asset mix for a scope: all investment accounts, an
account group, or one account. Each scope has its own target; none inherits
another's, so an account you invest by another plan can have its own or
none. Purser shows how far the mix is from it and never says what to buy or
sell.

- **On the Allocation tab**, **Set a target** in the **Your asset mix**
  card opens **Target for** the scope (All accounts, an account group, or
  the account on its own page): a share for each class, the total added up
  as you type, and **Save**. Purser saves it only when the shares add up to
  exactly 100% and says why otherwise. With a target, the table gains
  **Target** and **Drift** ("+3.2 pts · +$12,400.00": the class's share less
  its target, and its value less the target's share of the total), a thin
  **Target** bar sits under the mix bar, and **Edit target** opens the
  dialog again, with **Clear target**. The tab offers no target for a tax
  type or on a past **As of** day, and a closed account's target is shown
  but cannot be changed.
- **Set it** with `PUT /investments/allocation/target` (write scope), for
  example `{"group": "retirement", "mix": {"us_stocks": "60", "bonds":
  "40"}}`: no `account_id` or `group` for all accounts. The shares follow a
  security's mix rules: a class left out is 0, up to four decimal places,
  adding up to exactly 100%. `"mix": null` clears it. An agent sets it with
  `set_target_mix(mix, account, group)`, only with the shares you give it,
  and `{}` clears it. A closed account keeps its target, but it can no longer
  be changed.
- **Read the drift** with `GET /investments/allocation` for the same scope:
  `target` is the scope's target, and each class has its target share, its
  drift in points (its share less its target share, both as shown) and in
  dollars (its value less the target's share of the total). A class the
  target names that you hold nothing in is listed at 0. **Unclassified** has
  no target, so the drifts in dollars and the unclassified value add up to
  0. A tax type has no target, and neither has a past day (`as_of`): Purser
  keeps only today's target. An agent reads the same through `asset_mix`.

## Tax lots and equity awards

In the Purser UI, open a holding on **Investments** or on the account's
**Holdings** tab to open its lots. For an account that has equity awards,
the **Unvested** line also links to the vest schedule. These units stay
outside the holdings and net worth totals.

A position entered in Purser can also track its tax lots (acquisition date,
remaining shares, basis), and the account its equity awards and vest
schedule. A position's basis then comes from its lots, never an average, and
a sale draws on lots: the ones it names, or by the account's method
(first in unless changed) when every share is in a lot. Lot lists and award schedules load in bulk
with a previewed, idempotent capture. See
[Track tax lots and equity awards](../../how-to/lots-and-awards/).

## Where the value shows up

Positions entered in Purser are written into the same `holdings_snapshots` table
the feed fills, so everything that reads holdings picks them up unchanged:

- the account's balance is its cash plus its holdings' market value
  (`balance_method: "postings+holdings"`), on every account surface;
- `net_worth`, `balance_history` and the Grafana dashboards include it;
- `list_holdings` lists each brokerage account with its `source`, its value,
  and how many positions are on a stale close (`stale_price`) or have no price
  (`no_price`); named one account, it pages through its positions with their
  cost basis, in symbol order (`cursor`, `next_cursor`). A page never repeats
  a position, but each page reads the account's newest set when it is
  called: a position added meanwhile with a symbol before the cursor is not
  listed, and the daily price job can move later pages to a newer set;
- `whats_new` reports symbols whose price turned stale (`stale_prices`) and
  feed positions no price values yet (`unpriced_holdings`);
- the account page in the Purser UI shows a **Holdings** table for
  every brokerage account, entered in Purser or from SimpleFIN: each holding's
  value, unrealized gain and share of the account, a cash row and the total
  (the account's balance), with stale, unpriced and in-transit lines marked.
  It reads `GET /accounts/{id}/holdings/summary`, which computes every figure
  on the server. Its cost basis and gain total only the holdings whose gain
  is known, so a holding with no basis never counts as all gain.

See [Balances](../../explanation/balances/) for how the postings and holdings
figures combine, and [Events and webhooks](../../reference/events-webhooks/) for
`position.updated`, `price.stale`, `price.fetch_failed` and
`holding.unpriced`. Agents record share counts with `record_position`,
purchases with `record_buy`, sales with `record_sale` and splits with
`record_split`, and undo a wrong one with `reverse_position_event`
(reopening a closed position first with `reopen_position`); closing a
position is REST (or the Purser UI's **Edit positions**, which also records share
counts, purchases and splits).
