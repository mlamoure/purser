---
name: brokerage-holdings
description: >-
  Read and maintain brokerage holdings in Purser: answer from list_holdings,
  price a fund the feed sends with no value, mark buy and sell rows as
  securities trades, and, for a broker whose feed sends cash but no holdings
  (an employee stock plan, say), enter positions, purchases, sales, stock
  splits, tax lots and equity award vests from the broker's statements. Use
  when the user asks
  about their holdings or investments, shares a brokerage statement, holdings
  page, lot list or vest notice, or says a row is a buy or a sale.
license: PolyForm-Noncommercial-1.0.0
---

# Purser: brokerage holdings

A brokerage account's holdings come **from the bank feed** (SimpleFIN) or
are **entered in Purser** (`holdings_source` `manual`, set when the account is
created, or by an admin later). Amounts and quantities are decimal strings. Every write below needs
the `write` scope; without it, tell the human the figures instead.

Each brokerage account also has a kind (`investment_kind`: brokerage,
stock_plan, traditional_ira, roth_ira, 401k, roth_401k, hsa, 529, other), a
group (brokerage, retirement, other) and a tax type (taxable, tax_deferred,
tax_free), shown by `list_accounts`. When the human says what an account is
("that one is my Roth IRA"), set it with `update_account(account,
investment_kind="roth_ira")`: the group and tax type follow unless they say
otherwise. None of the three changes a value or net worth.

## Reading holdings

`list_holdings` answers in three tiers: a one-line headline, then per open
brokerage account `{account, source, as_of, market_value, positions,
stale_price, no_price, value_out_of_range, top[]}`, `totals.market_value` and
`truncated` (it does not return one row per symbol). `source` is `feed` or
`manual`; `top` lists the largest positions fitted to the response budget.

- Pass `account` for one account's positions with each `cost_basis`, in symbol
  order, a page at a time: call again with `cursor` set to `next_cursor` until
  it is null (`totals` is then that account's own). Pages are not a snapshot:
  changes between calls can affect which positions appear.
- A position's `cost_basis` is its total basis, or null when unknown (it then
  has no gain). On a feed account whose basis is far below the value on every
  line (a gain near 100%), the bank may send the cost per share where Purser
  expects the total. Tell the human: an admin says how the feed sends it
  (`update_account(account, feed_cost_basis="per_share")`, or `"ignore"`
  for a figure not to use; it needs an admin token, otherwise the human sets
  it under Account options -> Bank feed settings). It applies from the next
  sync.
- A position with `market_value: null` adds nothing to net worth: say so, never
  read it as 0. Without a price it has none yet; with
  `value_out_of_range: true` it has a close but the value is too large to
  store: ask the human to check the share count (recording a close will not fix
  it).
- On a feed account a `no_price` position is one the feed sends with no value
  (a plan-only fund no provider prices). Record its unit price from the plan's
  site with `record_price(symbol, date, close)` under its ticker (the feed's
  spelling is matched trimmed and upper-cased); weekly is enough. The row then
  shows `price_source` and turns `stale` when the price is old. `whats_new`
  lists such positions once as `unpriced_holdings`.
- A position marked `unpriceable` has a description where the ticker should
  be: no recorded price can value it, so never call `record_price` for it;
  tell the human instead.

## Performance

For "how did my investments do", "what did I earn apart from what I put in",
"how does this account compare with the S&P 500" or a holding's or a lot's
return, call `investment_performance`: Purser computes every figure, so never
add or divide rows yourself. Scope: all investment accounts, `group`
(brokerage, retirement, other), `tax_treatment`, `account`, `symbol` (a
holding) or `lot`; period `1m` to `all`, or `start` and `end`
(`end` alone is "as of"). Report `figures.gain` with `money_added`, and
`your_return` (money-weighted; a yearly rate over a year: say "a year"). Give
the benchmark's `return` and `difference_points` only when it has no `reason`;
otherwise say why (`no_provider`, `pending`, `no_closes`, `no_total_return`).
`by: "account"`, `"holding"`, `"tax_treatment"` or `"asset_class"` gives a short table; `series_uri` is the full
daily series. A figure with a `reason` is not known: say so, never estimate
it. Uncategorized rows on these accounts count as return
(`figures.uncategorized`); when they are large, suggest categorizing them.

## Asset mix

For "what is my asset mix", "how much is in bonds" or "where are my stocks",
call `asset_mix`: Purser counts each fund by what it holds, so never add the
classes up yourself. `asset_class` lists one class's holdings, `location`
adds where each class sits by tax type or account group, and `series_uri` is
the mix over time, which counts past days with today's mixes.

### Classify a fund

A holding with no mix is unclassified; Purser never guesses one, and neither
do you. To classify one, find the fund's fact sheet (or the plan's fund page)
and set its mix with `set_symbol_settings(symbol, mix={"us_stocks": "54",
"international_stocks": "36", "bonds": "9", "cash": "1"})`: each class's
percent, adding up to exactly 100; a class left out is 0. Use the symbol as
`asset_mix` lists it, a fund's description included. When the fact sheet's
figures do not add up to 100 (rounding, or a negative cash line from leverage
or pending trades), put the difference in the largest class and set cash to
0 instead of a negative figure. A single stock is all one class: ask the
human when you do not know where the company is. `asset_mix` lists up to 12
unclassified symbols at a time, largest first; after classifying them, read
again for the next. To get past funds you cannot classify, pass `offset`: the
number you left unclassified, or `symbols_next_offset` when you classified
none. `mix={}` clears a mix.

### A target mix

A person may set their own target mix for all investment accounts, an account
group or one account; each scope has its own. Set it only with the shares the
person gives you, never ones you choose: `set_target_mix(mix={"us_stocks":
"60", "bonds": "40"}, group="retirement")` (no `account` or `group` for all
accounts; `mix={}` clears it). `asset_mix` for the same scope then answers
`target`: each class's target, share and drift in points and dollars. Report
the drift as a distance from the person's target; Purser never says what to
buy or sell, and neither do you.

## Tax view

For "what did I sell this year", "what are my gains", "which losses could I
use" or "what turns long-term soon", call `tax_summary` (the taxable accounts
of a scope, `year` none for this one): the gains sold and not sold yet by
term, dividends and interest, the losses, the lots turning long-term within
90 days, and with `section` the year's sales, the holdings not sold yet or
the lots worth less than cost, whole rows a page at a time. Read the figures
it gives; never add rows up yourself. Purser reports gains and terms, not tax
owed, and detects no wash sale: say so, and that the broker's 1099-B is the
filing record. A feed account's sales exist only once the broker's closed
lots are captured (`upsert_lots`).

For "what if I sell 50 shares" or "which lots would a sale use", call
`sell_estimate` (account, symbol, quantity, and a method or the lots named):
the lots it draws, the proceeds at the latest close and the gain by term. It
records nothing. To compare methods, call it again with another; never add
rows yourself. A method draws on lots only: when it says shares are not in a
lot, a real sale recorded in Purser names which shares it sells. On a feed
account the broker's own method decides the real sale. Purser estimates no
tax.

## Buy and sell rows on a feed account

When holdings come from the feed, a buy or sell row ("YOU BOUGHT", "Buy",
"Reinvestment"...) is cash the feed's holdings already count, so it is a
securities trade, never spending or income. Purser never guesses which rows
those are.

- When the human says a row is a buy or sell:
  `update_transaction(transaction_id, securities_trade=true)` (never
  `category="equity.securities"`, which is refused).
- The answer's `suggestion_id` is a `trade_rule` card the mark proposed (a
  draft rule marking rows like it on that account; null when the rule would
  have nothing to do yet). Point the human at it, or
  accept it with `decide_suggestion` when they ask: it lands as a draft that a
  person activates.
- To write such a rule directly: `propose_rule(type="categorize",
  securities_trade=true, account=<the brokerage account>, match_field,
  match_mode, match_text)`, matching the broker's own wording (`preview_rule`
  first).
- Undo a mark with `update_transaction(transaction_id, category=<the right
  category>)`.
- Marking is refused on any other account (one whose holdings are entered in
  Purser records the trade with `record_sale` instead), a transfer, a split or
  an expected row.

After each sync Purser may post a "Balance adjustment" on such an account
(payee "Balance adjustment"): it puts the cash in step with the broker's
balance less its holdings, for example when the broker sent a deposit but
never its buy row. Leave it as it is; never offset it with a manual entry. The
human can switch it off per account (`update_account(account,
balance_true_up=false)`); past adjustments stay. When `whats_new` lists one
under `suspect_true_ups`, the adjustment equals what the rows it names would
leave if they were imported with the wrong sign: tell the human, who checks
those rows (the broker may have changed how it signs amounts); never correct
them yourself.

## Holdings entered in Purser

For a broker whose feed sends cash but no holdings, read the holdings page or
statement and call:

- `record_position(account, symbol, quantity, as_of, source_note=...)`: "I
  hold N shares as of D"; backdating is allowed. Pass the total `cost_basis`
  whenever the page shows it. Omitted, a re-count of an unchanged count keeps
  the basis, a changed count makes it unknown, and 0 shares have none.
- `record_price(symbol, date, close)` when a close is shown and no provider
  supplies one.
- A coin (bitcoin, ether): `record_position(..., kind="crypto")`, the
  quantity up to 10 decimal places (round ether's 18 to 10). A crypto symbol
  is priced only from Coinbase, as its USD pair. To hold both the ETF `BTC`
  and bitcoin, record bitcoin as `BTC-USD`. A coin already held under another
  name (`BITCOIN`) is made crypto with `set_symbol_settings(symbol,
  kind="crypto", coinbase="BTC-USD")`; its history stays. A coin Coinbase
  does not list is priced with `record_price`.

A `warning` in the answer means the position adds nothing yet: no price yet,
or, with `value_out_of_range`, a share count to check. A conflict error means
the position would hold shares on a day a closed position in that symbol held
them or sold out: positions never overlap, so record the new one after the day
the closed one sold out.

## Purchases

`record_buy(account, symbol, quantity, price, trade_date, fees=...)` records a
purchase (the first one of a symbol opens its position).

- Cash: `funded_from="cash"` when the cost left this account's cash (a buy
  from the account's balance); the default `"none"` is for money from outside
  it, such as a payroll plan deduction. `cash_already_recorded`,
  `transaction_id` and `force_cash` work exactly as for a sale.
- On a position that tracks lots, a purchase is ONE lot. When the broker's lot
  list was already captured, the purchase is one of those lots: pass
  `lot=<its reference or lot_id>` to link it (no second lot; the cash moves
  as usual; an unknown lot basis takes the price paid). Unlinked, a purchase
  the captured list already shows is refused (`coverage`) when a complete
  capture dated later already counts its shares, and otherwise adds them
  again; a different purchase of the same day simply opens its own lot.
  `link_not_absorbed` means no count from the broker dated between the
  purchase and the lot's capture day includes the shares: record the
  broker's count for such a day with `record_position`, then link; never
  record the buy unlinked to get past it.
- Otherwise the buy opens its lot: pass `lot_ref`, `plan` and `acquisition`
  (`plan_purchase`, say) when the broker shows them. If not, a later
  `upsert_lots` that lists the purchase gives its lot the reference and plan.
  On a position that tracks no lots these are refused, because the first lot
  starts lot tracking (earlier shares outside every lot, later sales naming
  lots): ask the human before passing `start_lot_tracking=true`.
- A linked buy's answer may list `unallocated_before_capture`: sales between
  the purchase and the capture day recorded before the link, drawing on no
  lot. Tell the human; reversing and recording them again (naming the lot)
  is how they draw on it.
- Run it with `dry_run=true` first when unsure, and tell the human the shares
  before and after, the lot and the cash.

## Sales

A sale moves cash: `record_sale(account, symbol, quantity, price, trade_date)`
puts the net proceeds on the account, booked against the system account
`equity.securities` (never income).

1. Run it with `dry_run=true` first and tell the human the shares before and
   after and the cash.
2. An error led by `cash_already_recorded` (or a dry run's `already_recorded`)
   means the account already shows a row of that amount. If it is the sale's
   cash, call again with `transaction_id` set to that row's id to link it; if
   it is a different payment of the same amount, call again with
   `force_cash=true` (audited).
3. `proceeds_to="none"` is for a sale with no cash (shares withheld for tax).

If the broker's row of that cash arrives after you recorded the sale, the
import links it in place of Purser's own row by itself; do not reverse or
re-record the sale for it. Until a sale's cash lands, `list_holdings` shows it
as `in_transit` inside the position's `market_value` (a line with quantity 0
after a sale of every share): it is the sale's cash, not a gain.

A row marked `securities_trade` (category `equity.securities`) that a recorded
trade holds moves only with its trade: never recategorize it or
`confirm_transfer` it. If the trade is right, leave it. If it is wrong (a sale
recorded twice, at the wrong price or date), `reverse_position_event(event_id)`
(the `event_id` from `record_sale`'s answer) undoes the shares and the cash;
then record it again. A closed position is reopened first with
`reopen_position(position_id)` (the `position_id` is in `record_sale`'s answer
and in the "position is closed" refusal), then closed again by a person once
corrected.

## Stock splits

`record_split(account, symbol, ratio, effective_date)`. `ratio` is new:old
shares, `"2:1"` for a 2-for-1 split and `"1:10"` for a 1-for-10 reverse split;
`effective_date` is the first day the shares trade split (the broker's
ex-date), never the record or pay date. Every share becomes that many and every
lot keeps its total basis and holding period: never record a split as a
`record_position` recount, which loses the basis per share. When the broker
paid cash for a fractional share, pass `cash_in_lieu` (a decimal string,
to the cent) and, if the position
tracks lots, `lot_method` or `lots` as for a sale (the account's method
when every share is in a lot). Tell the human the shares
before and after from the answer. A wrong split is undone with
`reverse_position_event(event_id)` (its cash in lieu goes with it), then
recorded again.

## Loading a history in one call

To load many events of one holding from a broker's history (purchases,
sales, counts, splits, vests of an award), send them together with
`record_position_events(account, symbol, events=[...])`: each event is what
`POST /positions/{id}/events` takes (`kind`, `occurred_on`, `quantity`,
`price`, `proceeds_to`, `funded_from`, `lot_method`, `lot`, ...), and a vest of
an award adds `award` and `ordinal` with `gross_quantity`, `withheld_quantity`
and `price` (the fair market value). Events of one day go in the order you list
them. The default is a dry run: check `refused` (the event it names and why),
then commit with `dry_run=false` and `expect_hash` set to the answer's
`plan_hash`. Nothing is written unless every event is accepted, and the whole
history is checked once at the end, so a purchase and the sale that emptied it
go in together even behind a lot capture already loaded. Sending the exact
same batch again is a no-op (`retry`). Ask for per-event detail with
`detail_offset` only when you need the event ids.

## Tax lots

Load a broker's lot list with `upsert_lots(account, as_of, captured_at,
completeness, positions=[{symbol, lots: [{external_ref, acquired_on, quantity,
basis_per_share | cost_basis, plan, acquisition}]}])`:

- `quantity` is the shares remaining in each lot on `as_of`. Omit the basis
  when the page does not show it (never send 0). Give `external_ref` when the
  broker shows a lot reference, otherwise a stable `ordinal` for lots of one
  date and plan.
- `completeness` is `complete` only when the list is the broker's whole list
  for that symbol.
- It is a dry run by default: tell the human the counts and conflicts, then
  commit with `dry_run=false` and `expect_hash` set to the answer's
  `plan_hash`, sending the same arguments (the same `captured_at`).
  `preview_stale` means something changed: dry-run again.
- Conflicts are never applied and never guessed away. A `quantity_decrease` or
  `missing_from_capture` means a sale or transfer out is not recorded yet:
  record it naming the lot (`record_sale(account, symbol, quantity, price,
  trade_date, lots=[{lot: <reference or lot_id>, quantity}])`, or
  `record_transfer_out` when there was no sale), then capture again; never
  invent a price. Re-sending an applied capture is a no-op.
- A purchase recorded before the capture without the broker's reference or
  plan is matched by its date and shares (`assign_ref`, `assign_plan` in the
  plan): no second lot. A `missing_from_capture` on a lot a buy opened, or a
  `possible_duplicate` in a partial capture, means the buy's details differ
  from the broker's (another date or quantity): check them with the human.

On a position that tracks lots, name the lots a `record_sale` drew on when
the broker shows its own lot choice. Otherwise a sale whose shares are all in
lots that day uses the account's method (first in unless the human changed it
with `update_account(account, lot_method=...)`, which you set only when they
say which lots their broker sells first). A sale with shares outside every
lot is refused (`allocation_required`): ask the human which lots or
`unallocated` shares were sold. A `record_transfer_out` always names its lots
or `lot_method`.

On an account whose holdings come from the feed, `upsert_lots` works the same
way, but the feed stays the share count: the capture never recounts, its lots
must fit in what the feed reported on `as_of` (`insufficient_unallocated`
otherwise: capture again after the next fetch), and the rest is not in a lot.
Never record purchases or sales there (the feed has them); record a split with
`record_split` and no `cash_in_lieu`, and link a vest to its captured lot.
`list_holdings` says where each line's cost comes from (`cost_source`: the lots
when they hold every share the feed reports, else the feed's figure), and
`list_lots` shows `over_count` when the lots hold more than the feed: a sale
whose closed lots are not captured yet, never one to infer. Record such a sale
from the broker's realized gains report: `upsert_lots` with `closed` rows per
symbol (`acquired_on`, `sold_on`, `quantity`, `proceeds`, `cost_basis`, the
lot's `external_ref` when shown; `partial` when only closed rows are sent).
Void a wrong one with `void_closed_lot(disposition_id)`.

## Equity awards

- `upsert_awards` loads grants and the vests still to come (same contract as
  `upsert_lots`).
- `record_vest(account, award=<grant reference or award_id>, vest_date,
  gross_quantity, withheld_quantity, fmv)` when a vest happens. If the lot list
  already holds that vest's lot, pass `lot=<its reference or lot_id>` to link
  it (no shares added); unlinked, it is refused (`coverage`) when a later
  complete capture already counts its shares, and otherwise adds them again. A
  vest whose every unit was withheld is recorded with withheld = gross (no
  shares). A refusal that the units exceed the grant means the figures
  disagree with the broker's: ask, do not adjust them.
- `unvested_known: false` or `complete: false` means the broker never gave a
  vested count: say the unvested total is not known rather than quoting the
  scheduled units as all of it.
- `list_awards` pages: follow `next_cursor` (an award's schedule pages the
  same way). A vest that will never happen is forfeited with
  `update_award_vest`; it counts once even when the broker also reports it as
  cancelled.

## Reading lots back and correcting

`list_lots`, `list_awards` and `realized_gains` read it back: unvested units are
never net worth, and `capture` (when the lots were read) is not the price
date. References are withheld from your answers unless you pass
`include=["external_ids"]`; you can always pass them as input.

- A wrong vest: reverse it (`reverse_position_event`) and record it again with
  `record_vest`; the same lot reference may be reused.
- A wrong buy: reverse it the same way (its cash goes with it) and record it
  again with `record_buy`. A buy that opened its lot takes that lot with it;
  one that linked a captured lot releases it, so link it again.
- A wrongly adopted lot: `void_lot` (after reversing any sale that drew on
  it). A wrong basis: `correct_lot_basis`.
- An award's name (its Vesting card's title) and a lot's name (its plan
  label) are the human's: when they want one called something else,
  `update_award(award, plan="...")` renames an award and
  `correct_lot_basis(lot_id, plan="...")` renames a lot, leaving its basis
  alone. `plan_source` says who named a lot or an award (`capture` or
  `person`); later captures keep a name the person set.
