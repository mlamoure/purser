---
title: Track tax lots and equity awards
description: Load a broker's lot list and award schedule into a position entered in Purser, record lot-aware sales and vests, and correct mistakes, through the REST API or MCP.
---

A position [entered in Purser](../../how-to/manual-holdings/) can also track
its **tax lots**: when each block of shares was acquired, how many remain, and
what they cost. An account can also hold **equity awards** (grants with a vest
schedule). Purser stores and checks this data and serves it back. Reading it
off a broker's site is your job or your agent's: Purser has no broker logins,
no scraping and no scheduling of its own.

Lots and awards are a sub-ledger:

- The share count is still the history of the position's events, so prices,
  balances and net worth work exactly as before.
- A position that tracks lots reports its lots' basis as its `cost_basis`.
  The basis is `null` while any share sits in a lot with no basis or outside
  every lot. It is never an average.
- Unvested award units are never counted in net worth, balances or holdings.

## Load a broker's lot list

A **capture** is one observation of the broker's lots as of a day. Send every
lot row the broker shows for a symbol, with the shares **remaining** in it:

```bash
curl -X POST https://purser.example.com/accounts/<account-id>/lot-captures \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{
    "as_of": "2026-11-14",
    "captured_at": "2026-11-14T15:02:00Z",
    "completeness": "complete",
    "source_note": "broker holdings page",
    "positions": [{
      "symbol": "ACME",
      "lots": [
        {"external_ref": "L-1001", "acquired_on": "2024-02-05", "quantity": "12.5",
         "basis_per_share": "101.250000", "plan": "Monthly purchase", "acquisition": "plan_purchase"},
        {"external_ref": "L-1002", "acquired_on": "2025-08-05", "quantity": "3",
         "plan": "Matching award", "acquisition": "rsu_vest"}
      ]
    }]
  }'
```

- **A dry run is the default.** The answer is the plan: changes such as
  `new_lot`, `recount`, `fill_basis` and `assign_ref`, any conflicts, and a
  `plan_hash`. Nothing is written.
- **To apply**, send the same body again with `"dry_run": false` and
  `"expect_hash": "<plan_hash>"`. If anything changed in between, the answer
  is `409` with `preview_stale` and a fresh `plan_hash`. Review the plan
  again before you commit.
- **Retries are safe.** The exact same request again (the same `captured_at`,
  `as_of`, note and rows) writes nothing and returns the first capture
  (`retry: true`). The same holdings read again later, with a new
  `captured_at`, records a new capture for freshness (`repeat_of`) and
  changes nothing else.
- **Identity.** A row matches a lot by `external_ref`, the broker's lot
  reference, when it shows one. Otherwise it matches by acquisition date,
  plan and `ordinal`. Rows of one date and plan without a reference need
  distinct ordinals, kept in a stable order between captures. Several lots
  from the same vest stay separate.
- **Purchases you recorded first.** A buy recorded before the capture may
  not have known the broker's reference or plan label. A row that matches no
  lot otherwise takes the one lot a buy opened on its acquisition date with
  no reference and no plan, when that lot holds exactly the row's shares:
  the plan shows `assign_ref` and `assign_plan`, and the lot takes the
  broker's reference and plan instead of a second lot being adopted. A buy
  recorded with the reference but no plan takes the row's plan too. Two
  such lots are `ambiguous_identity`. The quantity only confirms a single
  date match; it never identifies a lot by itself.
- **Basis.** Give `basis_per_share`, `cost_basis` (the total for the
  remaining shares), or both if they agree. A total you give is kept exactly
  as given. Leave both out when the basis is unknown: it stays unknown and is
  never stored as 0. A row with no shares left carries no basis.
- **`complete` or `partial`.** A `complete` capture lists the broker's whole
  list for each symbol it names. Purser then recounts the position **up** to
  the broker's total, because new lots explain the extra shares. A
  `partial` capture changes only the rows it lists and never changes the
  share count. Symbols a capture does not name are left alone.

Over MCP the same contract is `upsert_lots(account, as_of, captured_at,
completeness, positions, dry_run=true)`. Then commit with `dry_run=false,
expect_hash=...`. `captured_at` is required: a commit must repeat the request
exactly.

### What becomes a conflict

Purser never infers a sale, a deletion or an edit from a capture. When a
capture shows something the book cannot explain, it is a conflict, and
nothing is applied for that symbol:

| Conflict | Meaning | Resolve it by |
| --- | --- | --- |
| `quantity_decrease` | A lot has fewer shares than Purser holds for it | Recording the sale (or transfer out) that drew on it, naming the lot, then capturing again |
| `quantity_increase` | A lot has more shares | Reversing the wrong disposal, or voiding the lot and capturing again |
| `missing_from_capture` | A complete capture leaves out a lot that still holds shares | Recording what took it, or voiding it if it was wrong |
| `unexplained_decrease` | A complete total is below Purser's count, with every lot accounted for | Recording the disposal first |
| `basis_differs` | The broker's basis differs | Capturing again with `basis_policy: "replace"` |
| `basis_locked` | The basis differs, and a disposal already drew on the lot | Reversing the disposal, correcting the basis, recording the disposal again |
| `insufficient_unallocated` | A partial capture's new lots need more shares than sit outside lots | Using a complete capture, or recording the shares first |
| `ambiguous_identity` / `identity_mismatch` | Rows and lots cannot be told apart, or a reference names a lot of another date or plan | Adding references or ordinals |
| `identity_collision` | A row is a buy's plan-less lot, but giving it the row's plan would take another lot's date, plan and ordinal | Giving the row its broker reference, or voiding the lot it duplicates |
| `possible_duplicate` | A partial capture's new row may be a lot a buy already opened that day | Giving the row that lot's shares or reference, or reversing the buy and recording it again linked to the captured lot |
| `stale_capture` | The capture is older than one already applied: an earlier `as_of`, or the same day read at an earlier `captured_at` | Nothing: it is compared, never applied |

`skip_conflicts: true` applies the symbols that have no conflicts. It skips
the others whole and still records the capture as evidence.

## Lots on an account whose holdings come from the feed

An account whose holdings come from the bank feed takes lots too. The feed
stays its share count and value; the lots are the broker's record of what
those shares cost and when they were bought.

- The first capture of a symbol opens its position. A position already there
  for the symbol (from a Quicken history, or from a time the account was
  entered by hand) is the one the lots attach to.
- A capture never changes the share count. Its lots must fit in what the
  feed reports on `as_of`: more is the conflict `insufficient_unallocated`.
  If the broker's list already holds shares the feed has not reported yet (a
  reinvestment from today), capture again after the next fetch, or as of the
  feed's day. Fewer lots than the feed reports leave the rest "not in a lot".
- Purser never records a sale from a count the feed lowered. Until the
  broker's closed lots are captured, the lots hold more than the feed: the
  lots read shows it as `over_count`.
- A holding's cost comes from its lots when they hold every share the feed
  reports and every lot has a cost; otherwise it is the feed's own figure.
  Each holding line says which (`cost_source`: `lots` or `feed`). After a
  reinvestment the new shares are "not in a lot" and the cost is the feed's
  until the next capture.
- A vest you link to its lot counts as money you added on Performance, at
  its fair market value, not as a gain.
- Purchases, sales and counts are not recorded on such an account: the feed
  has them. A stock split is (`record_split`, without cash in lieu), so the
  lots split with the shares; a vest links its captured lot (`lot`).
- A symbol the feed sends with no ticker (a plan fund named by a description)
  takes no lots.
- Switching the account to holdings entered in Purser keeps the lots. Then
  record each holding's count as of the first day its holdings are entered
  in Purser (`record_position`): until you do, lot writes for it are refused
  there.

### Import a lot CSV

A broker's cost-basis or realized gains download loads as a capture. Open
lots and closed lots (rows with a sale date) can be in one file.

In the web app, open the account's **Holdings** tab and choose **Import
lots**, then pick the file (a holding with no lots yet has the same button
on its Lots card). The preview shows the lots it would add, close and update
for each holding. The reasons for a refusal appear directly under that holding. Choose
**Import**, or **Import the rest** to leave the refused holdings out.

- When some columns are not recognized, choose which column holds each of
  them; the columns Purser found are already chosen. The browser remembers
  your choices for the account. A download of one holding with no symbol
  column asks for the symbol. If you opened **Import lots** from a holding in
  **What if I sell…**, its symbol is already filled in.
- The date order is read from the file. When the file does not show
  whether the day or the month comes first, Purser asks: pick `MM/DD/YYYY`
  or `DD/MM/YYYY` under **Dates**.
- A file larger than 5,000,000 characters cannot be imported at once: split
  it by symbol.
- Set **As of** to the day the file was downloaded, and **Some lots only**
  when the file does not list every open lot of its holdings. The preview
  says the day the lots are as of.

An agent or script sends the same file to `POST /accounts/<id>/lot-imports`
with the file's text as `content`:

- Columns are found by their usual names (symbol or ticker, date acquired,
  quantity or shares, total cost or cost per share, date sold, proceeds,
  term, wash sale). When a file has two columns for one, the more specific
  is read ("Adjusted Cost Basis" over "Cost Basis"). When a file names them
  differently, send `column_map` (field to header) for those fields: the
  others are still found by name. "Price Per Share" and
  "Source" are read only through it, since they are often today's price and
  a description. A download of one holding with no symbol column takes
  `symbol`.
- Dates read as `YYYY-MM-DD`, `DD-Mon-YYYY` (`04-Mar-2024`), or slashed in
  `date_format` order (`mdy` or `dmy`). Without `date_format` the order is
  read from the file, where a part above 12 is the day; a file whose dates
  do not show it is a 422 `date_order_unknown`.
- Amounts may carry a currency sign or code (`$`, `€`, `£`, `USD`),
  separators and parentheses for negatives; market value and gain columns
  are ignored.
- A row Purser cannot read (no acquisition date, a quantity that is not a
  number, a symbol that is not a ticker) is refused, naming its row and
  column (422 `unreadable_file`). Columns it cannot find, or two columns of
  one name, are a 422 `columns_not_found` listing the missing fields, the
  file's own columns and the fields it found.
  A file of more than 200 symbols or 10,000 rows is refused: split it by
  symbol.
- It is a dry run by default, like any capture: check the plan, then commit
  with `"dry_run": false` and `expect_hash`.
- Importing the same file again, with the same mapping, on any day, changes
  nothing (`retry`): a new `as_of` is ignored, and the answer's `as_of` is
  the first import's. When the first commit skipped a symbol for its
  conflicts (`skip_conflicts`), the same file imported again is planned
  again, so that symbol can apply once its conflict is gone.
- That holds after you void a lot the file recorded: the same file does not
  record it again. Send the list as a new capture instead, with a new
  `captured_at`.

```json
{
  "content": "Symbol,Date Acquired,Quantity,Total Cost\nSYNTH,2024-03-04,60,480.00\n",
  "as_of": "2026-12-01"
}
```

### Closed lots: sales from the broker's report

On an account whose holdings come from the feed, a sale is recorded from the
broker's closed lots (its realized gains report), never from a count that
fell. Send them in a capture's `closed` rows, per symbol: `acquired_on`,
`sold_on`, `quantity`, `proceeds` (omit it when the shares left with no sale,
a transfer or a gift), `cost_basis` or `basis_per_share`, and the lot's
`external_ref` (or `plan` and `ordinal`) when the report shows it. Send the
capture `partial` when it lists closed rows only.

- A closed lot of a lot Purser held at the sale draws on that lot. One sold
  before Purser held it stands as a closed lot of its own, with its own
  acquisition date and cost.
- The broker's `term` and `wash_sale_adjustment` are kept; the adjustment is
  shown and never changes the gain.
- Identical sales (the same acquisition day, sale day and shares) need
  `occurrence` 1, 2, ...
- A sale already recorded is skipped; one recorded with other figures is the
  conflict `closed_differs`. `closed_exceeds_lot` and `basis_differs` mean
  the lot or its cost disagrees with the report.
- Closed rows are never stale, and they move no shares or cash.
- A wrong closed lot is voided: `POST /lot-dispositions/<id>/void`, or
  `void_closed_lot(disposition_id)` from an agent. To restore one voided by
  mistake, capture it again.
- An account whose holdings are entered in Purser takes sales as events
  only (`record_sale`, naming the lots): closed rows are refused there, and
  on the days of any earlier period when the account's holdings were entered
  in Purser.
- A closed row with no `ordinal` or `external_ref` that could be any of two
  lots of its day and plan is the conflict `ambiguous_identity`: give it one.
- A capture whose open lot list is older than one already captured is a
  stale conflict: send the closed rows on their own instead.

## Sell or move shares from lots

On a day a position's lots can be drawn on, a `sell` or `transfer_out` draws
on lots. Name them, or name a method:

```bash
curl -X POST https://purser.example.com/positions/<position-id>/events \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"kind": "sell", "occurred_on": "2026-11-14", "quantity": "5", "price": "150",
       "lots": [{"external_ref": "L-1001", "quantity": "5"}]}'
```

- **Specific identification:** `lots: [{lot_id | external_ref, quantity}]`.
  `{"unallocated": true, "quantity": ...}` takes shares that sit outside every
  lot. Use the broker's own lot choice when it shows one.
- **A method:** `lot_method` is one of:
  - `fifo`: oldest acquisition first.
  - `lifo`: newest first.
  - `hifo`: highest basis per share first. It is refused while a candidate
    lot has no basis.

  A method never takes unallocated shares.
- **Lots sold first.** A `sell` that names neither, when every share of the
  position is in a lot that day, draws by the account's own method: first
  in unless changed. Change it under **Account options -> Kind and tax
  type -> Lots sold first** (shown when the account's holdings are entered
  in Purser), with `PATCH /accounts/<id>` `{"lot_method": "lifo"}`, or with
  `update_account(account, lot_method="hifo")` from an agent. When the
  broker drew other lots, reverse the sale and record it again naming them.
- **Still named.** A `sell` with shares outside every lot that day, and every
  `transfer_out`, are refused with `allocation_required` until they name
  their lots or a method: only you know whether the shares outside every
  lot were sold.
- **Cash.** A sale's cash works exactly as on any position entered in Purser: the
  double-count check, `transaction_id` links and `settle_on` all apply.
- **What is recorded.** Each disposition records its basis, its share of the
  net proceeds, the realized gain when both are known, and the term. A
  disposal is `long` only after the one-year anniversary of the acquisition.
- **Basis is conserved exactly.** The disposal that empties a lot takes the
  remaining basis. A sale's proceeds are split across its lots exactly, and
  no lot gets a share of the other sign.
- **`transfer_out`** records shares that left with no price and no cash, such
  as a move to another broker. It is never a sale.

Over MCP: `record_sale(..., lots=[{lot, quantity}])`,
`record_sale(..., lot_method="fifo")` or `record_sale(...)` alone for the
account's method, and `record_transfer_out`.

### See what a sale would do

Before you sell, ask what the sale would draw. Nothing is recorded. On the
**Tax** tab, **What if I sell…** opens a dialog: pick a holding, the shares,
and First bought, Highest cost, Last bought or **Choose lots**; it shows the
proceeds, the gain by term and the lots the sale would use, and
**Ask your agent about this sale** hands it to your agent. The same estimate
over the API:

```bash
curl -X POST https://purser.example.com/positions/<position-id>/sell-estimate \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"quantity": "15", "method": "hifo"}'
```

- **Which shares.** `method` is `fifo`, `lifo` or `hifo`; with neither a
  method nor `lots` it is the account's own method. Or name the pieces:
  `lots: [{lot_id, quantity}]`, with `{"lot_id": "unallocated", ...}` for
  shares outside every lot, adding up to `quantity`.
- **What it answers.** The lots the sale would draw, each with its shares,
  basis, part of the proceeds, gain, term and `long_from` (the day it is
  long-term from); the proceeds at the latest close, with no fees; and the
  gain by term over the lots whose basis is known.
- **Shares outside every lot.** A method draws on lots only. When the
  holding has shares outside every lot, `not_in_lot` counts them and
  `lots_only` is true: a sale recorded in Purser has to name which shares it
  sells. When the lots hold fewer shares than you asked, the estimate covers
  the lots (`beyond_lots` is the rest).
- **Lots captured today** can be drawn on from tomorrow (`from_tomorrow`).
- **No estimate** for a holding with no lots (`no_lots`) or whose lots hold
  more than the account (`over_count`): bring the lots up to date first.
- **A feed account.** The broker's own lot method decides which shares the
  real sale uses (`holdings_source: "feed"`).

Over MCP: `sell_estimate(account, symbol, quantity, method="fifo")`, or
`lots=[{lot, quantity}]`. Call it again with another method to compare.
Purser estimates no tax.

## Record a purchase against a captured lot

A purchase is one fact: the lot (its date, shares and price) and the cash it
used. On a position that tracks lots, a `buy` (`POST /positions/{id}/events`
with `"kind": "buy"`, MCP `record_buy`) either opens its own lot or **is** a
lot the broker's list already holds:

- **The capture came first.** Pass `"link_lot": "<lot id or reference>"`
  (MCP `lot`). No second lot opens, and the cash moves exactly as for any
  buy (`funded_from: "cash"`, or `transaction_id` to link the broker's transaction).
  The lot must be adopted from a capture, acquired on the buy's date (or the
  `acquired_on` you give in `lot`), hold the bought shares (fewer if some
  were sold before the capture), and be linked to no other buy and no vest.
  A known basis must agree with the price paid (`409 basis_differs`); an
  unknown one takes it. The price paid, fees included, is the basis: Purser
  computes no tax.
- **Shares count once.** The buy's shares count from its own date, so net
  worth does not dip between the purchase and the capture. The capture's
  count already includes them: the buy is accepted only when a count dated
  from the buy to the lot's capture day, recorded after the buy, absorbs
  them, otherwise it is `409 link_not_absorbed` naming the first day they
  would count twice (record the broker's count with `record_position`, or
  record the buy without linking). A linked buy dated on the capture's own
  day goes first in that day, so every count of that day already holds it.
- **The lot counts as the purchase from the buy's date.** Its basis is in
  the position's basis from that day, and a sale between the buy and the
  capture day can draw on it, exactly as if the buy had been recorded first.
  Whichever you record first, every day shows the same shares, basis and
  unallocated shares, and a sale has the same basis, gain and term.
- **One case does not line up by itself.** A sale between the buy and the
  capture day that you recorded before the link drew on no lot, and Purser
  never moves it onto the lot for you. If the position tracked no lots
  then, the link is refused (`422 unallocated_disposal`) naming the sale; if
  you had recorded it as `unallocated`, the link is recorded and its answer
  lists it in `unallocated_before_capture`. Reverse that sale and record it
  again naming the lot.
- **The buy came first.** Record it as usual: it opens a lot. A later
  capture that lists it gives that lot the broker's reference and plan (see
  [Load a broker's lot list](#load-a-brokers-lot-list)).
- **Several purchases of one day are several lots.** A buy that does not
  link opens its own lot, whatever lots that day already holds. Link a
  purchase your broker's lot list already shows (`link_lot`): unlinked, it
  is refused (`422 coverage`) when a complete capture dated later already
  counts its shares, and otherwise its shares are added again. A purchase
  recorded twice by mistake is undone by reversing one of them.
- **Starting lot tracking.** The first lot a buy opens starts lot tracking on
  the position: its earlier shares sit outside every lot and later sales
  name lots. REST says so with `lot_tracking_started`; `record_buy` refuses
  `lot_ref`, `plan`, `acquisition` and `acquired_on` on a position that
  tracks no lots unless you pass `start_lot_tracking=true`.
- `"unallocated": true` keeps a buy's shares outside every lot.

```bash
curl -X POST https://purser.example.com/positions/<position-id>/events \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"kind": "buy", "occurred_on": "2026-11-05", "quantity": "4", "price": "25",
       "fees": "1", "funded_from": "cash", "link_lot": "L-1003"}'
```

`GET /positions/{id}/lots` shows the buy on a linked lot (`linked_by`: the
event, its date and its cash row; MCP `list_lots` `linked_by`). Reversing the
buy undoes its cash and releases the lot, which stays and counts from its
capture day again; a basis the buy filled goes back to unknown, so the
corrected buy fills it at its own price. The reversal is refused while a sale
draws on the lot before the capture day, or draws on a basis the buy filled.
The lot cannot be voided while the buy stands. In the Purser UI, **Record buy…** (a position's **⋯** menu) under
**Edit positions** (on the account's Holdings tab) offers "This purchase is lot…" with the day's captured lots.

## Load awards and record vests

An award capture lists each grant (`grant_ref`, `symbol`, `granted_on`,
`granted_quantity`, `cancelled_quantity`, the broker's `vested_quantity`) and
the vests still to come (`schedule: [{vest_date, quantity}]`). Send it to
`POST /accounts/{id}/award-captures`, or over MCP to `upsert_awards`. It
follows the same dry-run, `expect_hash`, retry and conflict contract as a lot
capture.

Purser applies these changes:

- new grants and new vests
- more granted units: the dividend units a broker adds to an award each
  quarter raise its size (the preview shows the size it replaces as `before`)
- a re-estimated scheduled quantity
- more cancelled units
- a new reported vested count

These are conflicts, never applied:

- fewer granted units (Purser expects a grant only to grow; if Purser's figure
  was wrong, correct it with `PATCH /awards/{id}`)
- fewer cancelled units
- an award whose vested, scheduled and cancelled units would come to more than
  were granted (`schedule_exceeds_grant`). The message gives the units. The
  likeliest cause is a broker's vested count that has not caught up with a
  vest you recorded after it: the broker's next statement with the updated
  count, or a larger grant, then applies; or, if the recorded vest was wrong,
  reverse it
- a scheduled future vest that a complete capture no longer lists. Purser
  never forfeits it by itself; forfeit it explicitly with
  `PATCH /award-vests/{id}` (MCP `update_award_vest`).

Purser works out each award's units from all the evidence:

- **Vested:** the broker's reported vested count, plus the vests you
  recorded after its date. Purser keeps that count when a later capture
  leaves it out. Vests you recorded on or before its date are already in it,
  so they are never counted twice.
- **Cancelled:** the larger of the broker's cancelled count and the units of
  vests you marked forfeited. Both describe units that will never vest, so a
  forfeiture the broker also reports as cancelled is counted once.
- **Unvested:** granted minus cancelled minus vested. It is split into
  **scheduled** units (dated vests still to come) and **unscheduled** units
  (no vest date yet).
- **Unknown:** if the broker never reported a vested count and the recorded
  vests and schedule don't account for every unit, Purser reports only the
  scheduled units and marks the total as not known (`unvested_known: false`,
  `complete: false`).
- **Limits:** a capture, a vest, reinstating a vest, or correcting granted or
  cancelled units is refused if vested, scheduled and cancelled units would
  add up to more than the grant.

When a vest happens, record it:

```bash
curl -X POST https://purser.example.com/awards/<award-id>/vests \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"vest_date": "2026-11-05", "gross_quantity": "10", "withheld_quantity": "3.5", "fmv": "60"}'
```

- **By default** a `vest` event adds the net shares (gross minus withheld)
  and opens their lot, with the fair market value as its basis.
- **All units withheld** (`withheld_quantity` equal to `gross_quantity`): the
  vest is recorded with no shares and no lot.
- **If you already captured the broker's lot list,** the vest's lot is
  already there. Pass `"lot": "<lot id or reference>"` to **link** it
  instead: no shares are added. The lot must meet all of these:
  - on the award's account and symbol
  - acquired on the vest date
  - holding the net shares, or fewer if some were sold before the capture
  - with the fair market value as its basis
- **Several vests of one day are several lots.** A vest that does not link
  opens its own lot beside any other lot of that day, such as another
  award's vest or a plan purchase. Link a vest your broker's lot list
  already shows (`lot`): unlinked, it is refused (`coverage`) when a
  complete capture dated later already counts its shares, and otherwise its
  shares are added again. Reversing the vest event undoes it.
- **Retries are safe.** The same vest again with the same figures is a no-op
  (`already_recorded`). Different figures are a `409 vest_conflict`.

Unvested units appear in these places, always outside net worth:

- `GET /accounts/{id}/awards` and MCP `list_awards`: the units per symbol,
  their value at the latest close, and the next vest.
- MCP `list_holdings`: an `unvested` block per account (the three largest
  symbols; `unvested_more` counts the rest).

`list_awards` answers a page at a time: the awards, or with `award` one
award's vest schedule, continue with `next_cursor`. The per-symbol summary
comes on the first page.

## View lots and vesting

In the Purser UI, open **Investments** or the account's **Holdings** tab and
select a symbol (or select its arrow to see its lots in the table). A symbol
the account no longer holds is listed under **Sold holdings** below the
table. **Lots** lists open lots
oldest first, with shares left, basis, value and term. Turn on **Show closed
lots** to see fully disposed lots, including those from an earlier position
in the same symbol. Select an acquisition date to see how the lot opened,
what sales or transfers drew on it, and the register link for a sale that
moved cash. The Lots card shows the date of the last broker lot capture.
Shares outside every lot have no lot basis. For the year of a sale, the
card shows known realized gains by term and identifies partial totals.

When an account has equity awards, **Unvested** shows units and their
approximate value outside the account total. **Vesting schedule** opens
the holding even before the first vest. The holding's **Vesting** card
shows the next vest and separates delivered shares from units withheld for
tax. A recorded vest can link to its lot. On a fully vested award with vest
rows, select **Show schedule** to expand it. **Edit positions** opens the
account's positions.

On an account whose holdings come from the feed the page is the same, with
these differences:

- The shares, value and price are the feed's. The **Cost basis** tile says
  whether the cost is from your lots or from the feed.
- Shares the feed reports beyond the lots show as **Not in a lot**. When the
  lots hold more than the feed reports, the card says so: a sale whose
  closed lots are not captured yet. The card's **Total** is then what the
  lots add up to, while the tiles above keep the feed's figures.
- **Show closed lots** also lists the broker's closed lots that drew on no
  lot of Purser's, with the sale date, proceeds (or "no sale"), cost, gain,
  term and any wash-sale adjustment. A lot's drawer lists the closed lots
  that drew on it, with the capture they came from. **Void** removes a wrong
  one after you confirm.
- A symbol with no lots yet shows an empty Lots card; ask your agent to
  capture the broker's lot list.
- There is no **Edit positions**: the feed is the share count.

## Read it back

- **Lots:** `GET /positions/{id}/lots` (MCP `list_lots`) returns the lots in
  FIFO order, a page at a time. Its summary gives:
  - the shares in lots, and the shares outside every lot (unallocated)
  - the shares in lots with no basis
  - the lots' total basis
  - `capture`: when the broker's lots were last captured

  With `returns=true` each lot also carries `total_return` (its cost grown
  with the security's total return, dividends included) and
  `benchmark_return`, both from its purchase to today or to its sale; the
  benchmark is the first in Settings, Market data unless `benchmark` names
  another (or `none`).

  The price's own date, `price_as_of` on the position, is a different kind
  of freshness.
- **One lot:** `GET /lots/{id}` returns a lot and every disposition that
  drew on it. A disposition shows `live: false` once its event is reversed.
- **Realized gains:** `GET /accounts/{id}/realized-gains?year=2026` (MCP
  `realized_gains`) gives totals by term. Shares without a basis or proceeds
  are counted, never valued as 0. Purser computes no tax.
- **Sales for a tax year:** `GET /investments/tax/sales?year=2026` lists
  every lot sold that year across your taxable accounts (an `account` or a
  `group` narrows it), with totals by term. Accounts that are not taxable
  are named in `left_out`. A sale recorded without lots shows its running
  average cost (`cost_source: "average"`) and no term. An account whose
  holdings come from the feed lists its sales only once the broker's closed
  lots are imported, and `feed_accounts` says when its lots were last
  imported. `GET /investments/tax/sales.csv?year=2026` downloads the same
  sales in Form 8949 column order, (a) to (h), then the part and the
  account. A figure Purser does not know is left empty, and so is the cost
  of a sale at average cost. Purser computes no tax: your broker's 1099-B is
  the record to file from.
- **Not sold yet:** `GET /investments/tax/unsold` shows what selling today
  would realize across your taxable accounts. `view=holding` (the default)
  lists each holding with its lots' gain by term, `view=lot` every lot from
  the largest loss down, and `view=losses` only the lots worth less than
  they cost. Each lot says the day it turns long-term (`long_from`). Shares
  outside every lot, and lots with no cost or no price, are named in
  `excluded` and left out of the totals.
- **The tax picture:** `GET /investments/tax?year=2026` (MCP `tax_summary`)
  gives the Tax tab's figures for your taxable accounts: the gain sold that
  year by term, the gain not sold yet and the losses by term, the year's
  dividends and interest, and the lots turning long-term within 90 days.
  Each figure is the total of its list above. The MCP tool's `section`
  (`sales`, `unsold`, `losses`) lists the rows a page at a time.
- **Captures:** `GET /accounts/{id}/captures` lists the account's captures,
  newest first.

## Name an award or a lot

An award's name, the title of its Vesting card, and a lot's plan label start
as the text the capture brought in (usually the broker's plan name). They are
yours to change:

```bash
curl -X PATCH https://purser.example.com/awards/<award-id> \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"plan": "Signing grant"}'

curl -X PATCH https://purser.example.com/lots/<lot-id> \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"plan": "Employee purchase plan"}'
```

In the Purser UI, select **Rename** beside an award's name on its Vesting
card, or beside a lot's name in the lot's details. Beside the name, Purser
says where it came from: "named by you", "named by the capture of" the
capture's date, or "named when it was recorded" for a lot a buy named.
`GET /lots/{id}` dates the capture in `plan_named_on`.

An agent renames an award with `update_award` and a lot with
`correct_lot_basis`, each with `plan`. A `null` or blank
`plan` clears the name. A lot's name alone leaves its basis as it is, and is
accepted even after a sale drew on the lot.

A name you set stays: a later capture of the same award or lot keeps it, and
still recognises the lot by the broker's own label, so nothing is adopted
twice. Each award and lot says where its name came from: `plan_source` is
`capture` (it came with the record: the capture or import that adopted it,
or the buy that opened it) or `person` (set as above), and an award's
`created_at` dates the capture that brought it in. Both changes are audited
(`award.update`, `lot.plan`); the audit records that a name was set or
cleared, never its text.

## Correct a mistake

Every correction is audited. Events are corrected by reversal; lot-basis
corrections update the lot and retain the previous and new basis in the audit log:

- **A lot opened by an event** (a buy or a vest) goes when you reverse that
  event: `POST /position-events/{id}/reverse`, MCP `reverse_position_event`.
  The lot shows as `reversed`, and its reference is free, so you can record
  the corrected buy or vest with the same reference. The reversal is refused
  while a disposal still draws on the lot: reverse the disposal first.
- **A lot adopted from a capture** is voided with `POST /lots/{id}/void` (MCP
  `void_lot`). Then capture again with a new `captured_at` to record the
  right lot. The void is refused while a disposal draws on the lot, a vest
  is linked to it, or a buy records its purchase (reverse that buy first).
- **A wrong buy linked to a captured lot**: reverse it; the lot stays and is
  free again, so record the right buy linking it.
- **A wrong basis** is corrected with `PATCH /lots/{id}` (MCP
  `correct_lot_basis`), only while no disposal has drawn on the lot.
  Otherwise reverse the disposals, correct the basis, and record them again.
- **A vest linked to the wrong lot**, or one recorded with every unit
  withheld, goes back to scheduled with `PATCH /award-vests/{id}`
  (`"status": "scheduled"`).

## Privacy

Lot references and grant ids are account identifiers. They are encrypted at
rest. Agents never see them unless a call asks with `include:
["external_ids"]`, and REST omits them for non-admin API tokens. You can
always pass a reference to name a lot or an award. A call that withholds
descriptions leaves out plan labels; one that withholds amounts leaves out a
lot's basis (its per-share figure too), proceeds and gains, the price and
fees of each position event (including a split's cash-in-lieu sale) and a
vest's fair market value. Share counts stay. Realized-gain totals are
aggregates and always stay. The sales CSV is made of single amounts, so a
download that withholds amounts is refused. See
[Privacy and agents](../../explanation/privacy-and-agents/).

## Not covered

These are out of scope:

- tax computation and wash-sale detection (the sales CSV follows Form 8949's
  columns; a broker's wash-sale adjustment is shown, never worked out)
- ESPP qualifying flags
- corporate actions other than stock splits (a split keeps every lot's basis
  and holding period: see
  [Record a stock split](../../how-to/manual-holdings/#record-a-stock-split))
- importing a CSV lot export
- vest events in the forecast

For `record_vest` and `POST /awards/{id}/vests`, `withheld_quantity` is
required. Supply explicit zero only when the evidence confirms nothing was
withheld. Sold or withdrawn shares do not establish tax withholding. If the
historical withholding is unknown, keep the owned lot and award baseline and
leave that vest event unrecorded until evidence is available.

Importing lots does not correct cash. For a manual brokerage account, use
[cash reconciliation](../reconcile-an-account/) with `component: "cash"`,
excluding both securities and unvested awards from the cash target.
