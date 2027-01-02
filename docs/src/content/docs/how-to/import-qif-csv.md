---
title: Import QIF and CSV
description: Load bank history from a Quicken QIF or CSV export with a mapping-first preview, per-account cutoffs, payee-level category overrides, and content-hash idempotency.
---

When an account has no SimpleFIN feed, or you want history older than the feed
reaches, import a file your bank exports. Purser reads Quicken **QIF** and two
**CSV** layouts through `POST /import/qif` and `POST /import/csv` — a two-step
**preview then commit**, sharing one planner so every rule below applies
identically to QIF and CSV. A file with a date before 1900 or after 2100 is
refused (422) with the file's line, for example `CSV line 3: date '1/1/2150'
is outside 1900 to 2100`; an investment record in a QIF file with such a date
is counted and not imported, as one with no date is.

Coming from Quicken for Mac? It has no QIF export, and its CSV export loses
split lines, transfer links and closed accounts. Purser reads its data file
directly: see [Move from Quicken for Mac](../move-from-quicken-mac/).

## Preview, then commit

The preview is a strict, read-only dry run: it resolves your account mapping,
suggests a cutoff and a sign per account, and returns the **real** counts it
gets by checking content hashes against the database. Its per-account numbers
equal what the commit will do for the same request — an exact rehearsal where
only the commit writes rows. Adjust mapping, cutoff, and invert, then commit the
identical request.

The commit's result also says how many of the rows it created have no
category (`uncategorized`; **No category** in the web app): rows the file left
uncategorized, or split rows whose lines left part of the amount unexplained
(rows the file marks uncleared land expected and are not counted).
They do not need review one by one; the **Needs attention** page lists them
together as [Other uncategorized transactions](../../how-to/review-new-transactions/#imported-rows-with-no-category).

## Mapping first

Every file account maps to one Purser account: an existing one (its id or
path), `{"create": {"name": ..., "type": ..., "path": ...}}` for one the commit
creates (each field may be left out: the file account's name, its type in the
file, and a path under `assets` or `liabilities` made from the name), or
**null** to leave it out. Nothing is created before the commit, and the same
request again finds the account its first run created. A single-account file
uses the parser's `__default__` name; a `create` for it needs a `name`.

The preview helps with the map:

- `existing_account` on each file account: the Purser account its suggested
  path or its name finds (`match` says which; case ignored; a name two accounts
  share finds none). A closed Purser account found this way is mapped when the
  import would write nothing to it (a re-import of rows it already holds);
  when it would write rows, it carries `review` and the suggested request
  leaves it for you: reopen it, create another account, or leave this one
  out. The preview refuses a request that writes to a closed account, as the
  commit does.
- An account the file names only in its transfers (`[Savings]` in a
  one-account export) is listed with `transfers_only: true` and no rows of its
  own. Map it to an account to book each such transfer on both sides, create
  it, or leave it out (`null`): the transfer is then one-sided on the imported
  account. A `create` for a name the file does not have is refused.
- `will_create` on each account the request creates: the name, type and path
  the commit will use; `suggested_path`, where a new account for it would go
  (null for `__default__` and for a name no path can be made from: a `create`
  then needs a `name`).
- `new_transactions` on the preview and the result: the transactions the
  request adds, each transfer once for both its sides, the same number in
  both.
- `suggested_request`: the request to start from, the one you sent with what
  it does not say filled in, balance-only names included. It never carries
  your `category_overrides`: they name payees, which a preview never echoes,
  so send them with it. Each
  file account goes to its `existing_account`, else is set to be created; an
  account named only in transfers goes to its `existing_account`, else is left
  out; an investment account is left out; of two accounts whose names give one
  path, the second is left out for you; `__default__` is left for you to
  map.

  The suggested request previews and commits as written, except for what only
  you can decide: an account the file does not name (`__default__`), a name no
  path can be made from, a closed match with rows to write, and a category
  whose name cannot become one. Each is marked in the preview (`review` on
  the account, the account missing from `suggested_request.account_map`, or
  `error` on the category), and the commit refuses a request that leaves one
  open, naming it. The preview's `accounts` also lists names used only in
  transfers, which the commit's `per_account` does not. An account a feed covers gets the feed's cutoff, and
  a card or loan whose signs look reversed gets `invert`. Each category the
  request does not map goes to its `existing_category` (see
  [Fix categories before you import](#fix-categories-before-you-import)). The
  web app's Import page starts from it too.

A file account mapped to **null** is skipped: its rows are removed before
planning and counted `skipped_unmapped`, and any transfer whose counterpart was
skipped degrades to a one-leg entry on the imported side. An investment
account (next section) may also simply be left out of the map.

A later import of the same file that maps the skipped account too completes
those transfers: the transfer is booked as it would have been with both
accounts mapped, and the earlier one-leg entry is absorbed into it, so the
other account receives its side and nothing is counted twice. The preview
counts `completed_transfers` (the side that held the one-leg entry) and
`transfers` (the side that receives its leg). A one-leg entry that is
`expected`, matched or on a closed account is not completed; the other side
is then counted `transfers_left_one_leg` and not booked.

## Investment accounts

Purser imports bank registers, not investment activity. A QIF file's
`!Type:Invst` sections (buys, sells, dividends, share moves, and the
investment side of transfers) are skipped and counted `skipped_investment` in
the preview and the commit, and the preview lists the account as `brokerage`.
An investment account you leave **unmapped** stays out entirely: a checking
transfer into it imports as a one-leg entry on the checking side, so the
checking balance matches Quicken's. Map it only if you want those transfers as
two-leg transfers into a Purser account; it then receives the transfers, never
the purchases. A brokerage balance adds the holdings' market value to its
postings (see [the two methods](../../explanation/balances/#the-two-methods)),
so importing the purchases as well would count every contribution twice. The
investment section never books a transfer of its own, so a contribution no
longer reaches checking twice either.

What those accounts were worth over the years comes from elsewhere: a Quicken
for Mac data file holds each account's holdings, prices and cash, and
[Move from Quicken for Mac](../move-from-quicken-mac/#investment-accounts)
records them. That import books the purchases' cash itself, outside spending
and income, so with it an investment account is mapped in both imports and
nothing counts twice.

## Cutoffs: manual owns the past, the feed owns the present

Each mapped account may carry a `cutoff` date. A row imports only when its date
is **strictly older** than the cutoff — the feed owns everything from the cutoff
forward, so manual history and SimpleFIN never fight over the same days. The
server **never imposes a cutoff you did not send**; the preview only *suggests*
one: the account's earliest feed-sourced transaction date minus a 3-day margin
(QIF carries transaction dates, while SimpleFIN posted dates run 1-3 business
days later), or null when the feed has not touched the account. This is the
per-request twin of the persistent [`feed_start`](../../how-to/simplefin/) boundary.

The suggestion belongs to the account the rows go into. A file that names no
account (`__default__`) has none until you map it: preview again with the
target you chose, and `suggested_request.account_options` carries the cutoff
(and `invert`, below) for it. A `create` that finds the account an earlier
import made gets that account's suggestion. An account your request already
gives `account_options` is left as you wrote it, so when you change its target,
leave its options out to be suggested the new target's.

The web app's Import page does this for you. Choose an account with a bank feed
and **Rows from … on are left to your bank feed** appears under it with the
suggested date filled in: change the date, or clear it to import every row. It
stays as you set it until you choose another account.

An account that [starts from the bank's balance](../starting-balance/) keeps
matching the bank when you import its older history: Purser lowers the
starting entry by exactly what the file brings in.

## Sign invert

Some banks export a card or loan file with spending as a positive number. A
per-account `invert` flips every row's amount before hashing, category
selection, payee memory, and transfer direction. The preview computes a sign
diagnostic and suggests `invert` when a credit-card or loan target looks
income-positive. On the Import page the box **Amounts look reversed for a
credit card: flip their signs** then appears under the account, ticked; untick
it if the file is right as it is. **Review** names each account whose amounts
will have their signs flipped. **Footgun:** re-importing the same file with invert toggled
produces a disjoint set of content hashes and therefore duplicates. The
preview's `skipped_dedup` count stays 0 across such a flip, which is the tell —
watch it.

## Transfers and the bracket convention

A row whose category is another account in Quicken brackets (`[assets.savings]`)
is a transfer, evaluated against both accounts' effective cutoffs:

- older than both cutoffs -> the two-leg transfer;
- inside both -> skipped (`skipped_cutoff`), the feed owns that window;
- split (older than one side, inside the other) -> degrades to a one-leg flat
  entry on the older side, which the post-import auto-link pass then pairs with
  the feed counterpart (see [Transfers](../../how-to/transfers/)). A transfer
  an earlier import already booked whole is not booked again, whatever the
  cutoffs now.

Two registers often date one transfer apart (the paying bank on the 1st, the
receiving one on the 3rd). When both sides are in the file and name each other,
rows of the opposite amount up to 5 days apart are one transfer, booked on the
earlier date. The amount is read as a number: `500` on one side and `500.00` on
the other are the same transfer. This relies on complete registers: export
every row of both accounts for the period. Two equal transfers a few days
apart whose other sides are missing from the file would be taken for the two
sides of one.

A file you imported with an earlier version of Purser whose transfer amounts
are not written to the cent (`500` rather than `500.00`) books those transfers
a second time if you import it again: this version reads such amounts in one
written form by design, and does not look for the form earlier versions stored.
Preview the file first. If the preview counts transfers you already have as
new, do not commit that file again, or import it with cutoffs that leave out
those dates.

The file's bracket is what pairs the one-leg row: the pass looks on the account
the bracket names for the row of the opposite amount within the household's
transfer window (5 days unless changed) and links
the two as one transfer, whatever either row's payee says (an empty payee,
or a broker's name, carries no sign of a transfer on its own). A one-leg row it
could not pair is listed in the import's result under `transfers_unpaired`,
with the nearest row of the opposite amount on that account within 14 days
(`candidate`) and the body of `POST /matching/confirm-transfer` that pairs the
two (`confirm_transfer`; the agent's `confirm_transfer` takes the same two
ids). The candidate is a row Purser already holds, so a token with `write`
but not `read` gets the list without it: `candidate` and `confirm_transfer`
are null, and `candidates_withheld` is true. A row the pass did pair that had a
category (a deposit a rule called salary, say) is listed under
`transfers_paired`, with the categories it had, so you can see which
categorized rows became transfers and undo one with `POST
/transactions/{id}/unlink-transfer`; without `read` only its `count` is given.
This is also what happens after you [replace an earlier
import](#replace-an-earlier-import) with `--unlink`: the bank transactions its transfers
had absorbed stand alone again, and the new import pairs its rows with them.

The auto-link pass never absorbs a row of an import into a transfer the same
import booked: both are rows of the file, which counts both (a second row of
the same amount beside a transfer is another row in that register, not the
bank's copy of the transfer). A row of a later import, the feed's or yours is
absorbed as before.

Zero-amount marker rows are structurally non-importable (the ledger rejects zero
postings), so the planner filters them into `skipped_zero_amount` before hashing
-- a $0 Quicken row can never fail a commit or half-form a transfer.

## Split transactions

A Quicken row can be split across several categories (`S`, `E` and `$` lines;
its category reads `--Split--`). Purser imports it as one
[split transaction](../../explanation/ledger/#split-transactions): one leg on the
bank account and one leg per category line, so a paycheck's gross pay and
taxes, or a store run that was half groceries, land in their own categories.

- A **transfer line** (`S[Savings]`) is taken out of the split and imported as
  an ordinary transfer to that account, which pairs with the savings account's
  own copy of the row in the same file. The money moves once, and the
  checking balance matches Quicken's. The preview counts these lines
  `split_transfers`; they follow every transfer rule above, cutoffs included.
- A line with no category goes to the uncategorized placeholder, never to
  payee memory. If the lines do not add up to the row's amount, the
  difference goes there too, counted `split_remainders`.
- A split left with a single category line imports as an ordinary row.

A split row is edited like any other split — its lines, or removing the
split ([Split a transaction](../../how-to/split-transactions/)) — but it cannot
be recategorized as a flat row, and neither the categorize pass nor a rule's
apply-history touches it. A file imported before split lines were read landed each split row whole under
`expenses.split`; importing it again dedups against those rows, so to get the
lines, purge that import's batch first (`purser admin purge-retired-rows`, see
the [CLI reference](../../reference/cli/)) and import again.

## Classes become tags

A QIF class, the part of a category after a slash, arrives as a
[tag](../../how-to/search-transactions/#tag-your-transactions):

| In the file | In Purser |
| --- | --- |
| `LFood:Dining/Trip` | category Food:Dining, tag Trip |
| `SFood/Trip` | the same, on that line of the split |
| `L/Trip` | no category, tag Trip |
| `L[Savings]/Trip` | a transfer to Savings, tag Trip |
| `LFood/Trip:Work` | category Food, tags Trip and Work |

Purser reads a colon in a class as the separator between two tags. No
description of the format settles this: Quicken documents `tag1:tag2` for its
CSV import. A subclass from an old version of Quicken (`/Elm St:Repairs`)
therefore arrives as a second tag, Repairs. Anything else after the first slash
is part of the tag's name. So a category that has a slash
in its own name, such as `Gas/Electric`, becomes category Gas with tag Electric:
rename it in the other program before you export, or merge or delete the tag
later.

A tag you already have is used, whatever its capitals. The import creates the
others, with the description from the file's class or tag list. The preview lists
them in `tags`, each with its `name`, the number of new `transactions` it goes
on and whether it is `created`. The result has the same list.

Rows you imported earlier do not change. If you import an old file again, it adds
nothing: rows that came in under a category such as `food.dining_trip` keep it
and get no tag.

`[Savings]/Trip` is a transfer now. Before Purser read tags, it was a category,
so the move counted as spending in one account and income in the other. Moves
imported then stay that way. To get them as transfers, with their tags,
[remove that import](#replace-an-earlier-import) and import the file again.

Purser does not count such a move twice when you import one side of it alone,
one account's file at a time. If the other account already has its side as an
ordinary row, Purser books only the new side. It then links the two as one
transfer, or suggests it under Needs attention. If the file has only the side
you already imported, nothing is added. A cleared mark the file now has on that
side still posts it.

If such a transfer names an account that is not in the file or in your
`account_map`, Purser treats that account as left out. The transfer arrives as a
one-sided row in the account you import, and the preview and the result count it
in `one_leg_transfers`.

Did you save a request for your imports? Names in `category_map`, in the
`file_categories` of an override and in `balance_only_categories` have no class
any more: `Food/Trip` needs `Food` now. The preview and the result list names in
`category_map` that match no category in the file in `warnings`, under the code
`category_map_unmatched`. A Quicken import with `investments` in its request
does not check them.

A CSV import brings no tags. A slash in its category stays part of the name.

## Fix categories before you import

A file brings its own category for every row. Purser files each one under a
category of the same name (`Housing:Rent` becomes `expenses.housing.rent`), or
under the path you give for that name in `category_map`. One file category
gets one root for all its rows: the type the file gives it (a QIF `!Type:Cat`
list marks each category income or expense, and so does a Quicken data file),
else `income` when its rows bring money in overall and `expenses` otherwise. A
refund lands in its purchases' category and nets against them. That is right when the source was categorized with care. Often
it was not: a catch-all category, one shop filed under three categories, a
category coarser than the ones you keep in Purser.

Correcting such rows after the import costs a reversal and a replacement for
every posted row. `category_overrides` corrects them **by payee, in the same
request, before any row is written**, so the rows are simply born with the
right category:

```json
{
  "content": "...",
  "account_map": {"Everyday Checking": "assets.checking", "Example Card": "liabilities.card"},
  "category_map": {"Shopping": "expenses.shopping"},
  "category_overrides": [
    {
      "payee": {"mode": "contains", "text": "example grocer"},
      "file_categories": ["Shopping", "Food & Dining"],
      "category": "expenses.food.groceries",
      "note": "the grocer was filed under two catch-alls"
    },
    {
      "payee": {"mode": "prefix", "text": "example energy"},
      "file_account": "Example Card",
      "direction": "debit",
      "category": "expenses.utilities.electricity"
    }
  ]
}
```

Send the same list to the preview and to the commit, on `/import/qif` and
`/import/csv` alike.

- **The payee is matched the way a [rule](../../how-to/rules/#matching-is-token-aware-not-substring)
  matches it**: case, accents and punctuation are ignored, and a match stops at
  word boundaries. `mode` is `equals`, `prefix` or `contains`; `contains
  "ridge"` does not match `Bridge Toll`. The text is the file's payee, not its
  memo.
- **The first entry that matches wins.** Put the narrow entry before the wide
  one; whatever happened to a row is explained by one entry.
- **An entry decides a row, or one line of a
  [split row](#split-transactions).** In a split, each category line is tested
  on its own: `file_categories` reads the line's category and `direction` the
  line's own sign, so one line of a paycheck can move while the others stay.
- **Conditions narrow it**, and all that you set must hold: `file_account`
  (the file's account name, as in `account_map`), `direction` (`debit` for
  money out, `credit` for money in, after `invert`), `file_categories` (only
  lines the file has under one of these names, spelled as the preview's
  `categories` lists them), and the amount and dates a
  [rule](../../how-to/rules/) takes: `amount_exact`, or `amount_min` and
  `amount_max`, on the line's own amount with its sign after `invert` (money
  out is negative, so `amount_min: "-700.00"` with `amount_max: "-500.00"`
  takes a payment of 600.00), and `effective_from` and `effective_to`, the
  first and last day of the rows it takes, both included.
- **Left alone:** transfers, the transfer lines of a split, and opening
  balances are never touched. A row or line the file left **without** a
  category is touched only by an entry whose `file_categories` contains
  `null`; otherwise it goes where it always did, to payee memory or to
  uncategorized. Payee memory is the category last chosen for the payee on
  the row's account, for money going the same way; the rows this import has
  already written count, the ones an entry just decided included.
- **The target** is a category path. One that does not exist yet is created,
  as for `category_map`, under `income` or `expenses`. Or, instead of a
  `category`, `"balance_only": true`: the line is a
  [balance adjustment](#balance-adjustments). Or it is a file
  account's name in brackets, `[Example Card]`: a row or split line the file
  left **without** a transfer link becomes a transfer to that account, as if
  the file had linked it. It pairs with the other account's side of the same
  transfer: a row of the opposite amount, dated up to `within_days` away (5
  by default, the default of the household's transfer window; at most 14; 0
  for the same day only), that the other register sends back the same way or
  that the file links to this account without a row of its own here. The
  nearest date pairs first, then file order, and a row pairs once at most.
  The transfer is booked on the earlier of the two dates. With no such row
  the line books both sides by itself, and it lands as a one-leg row when
  that account is left out. Send a line to an account whose register holds
  the other side as its own row only together with that row, or the money is
  counted twice there: the preview counts the lines that paired and those
  that did not (below). A row
  an earlier import booked under a category is never booked again: the
  transfer is completed from it, the row absorbed into it as a later import
  completes a one-leg row (see [Mapping first](#mapping-first)), so the money
  moves once. The account must be one the file has, or one `account_map`
  names.
- A misspelled field is refused rather than ignored, and a request takes at
  most 2,000 entries. How much matching one import may do is bounded too:
  see [Size limits](#size-limits).

### What the preview tells you

The preview names each entry by its position in your list, counting from 0, and
never repeats a payee:

- `category_overrides`: per entry, the `rows` and `lines` it decides among
  those this import will write, their total `amount`, the file categories they
  come from (`from_categories`), and beside them `already_imported` and
  `skipped_cutoff`: matching rows an earlier import already holds, and matching
  rows a cutoff leaves out. `left_out_by_amount` and `left_out_by_dates`
  count the lines of the file its payee and other conditions take but its
  amount or its dates leave out, so a range that is off by a sign or a day
  shows here. An `[account]` entry adds, of the lines it sends that this
  import writes, `paired_lines` (joined by the other register's side, at
  most `most_days_apart` days away) and `unpaired_lines` (no side within
  `within_days`: each books the whole transfer by itself), with
  `unpaired_dates` (the first 20). An unpaired line whose other side is in
  the file under a category is money counted twice: widen `within_days`, or
  send that side back too. When you import a file again, do not narrow
  `within_days`: a line an earlier run paired with a side a wider window
  reached is then left unpaired, and it books its transfer a second time.
- `category_overrides_unmatched`: the entries that match nothing in the file,
  usually a typo or an entry a wider one above it shadows, and beside it
  `category_overrides_unmatched_detail`, why: per entry, how many of the
  file's payees its text matches (`payees_matching_text`: then `file_account`,
  `direction` or `file_categories` left out every line), and how many start
  with it or contain it as plain characters (`payees_starting_with`,
  `payees_containing`), with `left_out_by_amount` and `left_out_by_dates`
  and a `hint` that names the amount or the dates when they are what left
  every line out. Payee text matches whole words only, so
  `prefix "EXAMPLE AIR 0"` matches nothing in `EXAMPLE AIR 0000000000000`: the
  hint then says the text stops inside a word. Shorten it to `EXAMPLE AIR` or
  finish the word.
- `category_summary`: per file category, the lines this import will write
  (`before`), how many keep the file's category (`after`), and where the
  others go (`moved`). Without any entries it is a plain count and total per
  file category, which is a good way to find the catch-alls first.
- `category_paths`: the category path each file category's own lines land in.
- `categories_created`: the categories the import will create, the same list
  the commit returns.
- `categories_unresolved`: file categories that yield no path (`-`, `???`,
  `Food:`), each with the error the commit would refuse the import with. Map
  each one with `category_map` before committing.
- `category_details`: every file category in one row, as for a Quicken data
  file: its lines and total, the paths it resolves to (`exists: false` on one
  the commit creates), its `error`, and `existing_category`, the one category
  of yours whose name is its last name part (`Auto:Fuel` and your `Fuel`; case
  and surrounding spaces ignored), under the same root, when its own path does
  not exist yet. A root (`Income`, `Expenses`) and the uncategorized
  placeholders are never one.

In `category_map`, **null** means "No category": each line of that file
category goes to `expenses.uncategorized` or `income.uncategorized` by its
sign. Payee memory is not asked (a row the file left without a category takes
payee memory first: the category you last chose for its payee on that account,
for money going the same way), and the placeholders
are never listed in `categories_created`.

For the request above, a file with three grocer rows under `Shopping` reports:

```json
{
  "category_overrides": [
    {
      "index": 0,
      "category": "expenses.food.groceries",
      "rows": 3,
      "lines": 3,
      "amount": "-128.00",
      "from_categories": [{"file_category": "Shopping", "lines": 3, "amount": "-128.00"}],
      "already_imported": 0,
      "skipped_cutoff": 0,
      "left_out_by_amount": 0,
      "left_out_by_dates": 0
    }
  ],
  "category_overrides_unmatched": [1]
}
```

Two more entries, for an employer whose deposits and paycheck lines need the
amount and the date to tell apart, and for a card payment the two registers
date two days apart:

```json
[
  {
    "payee": {"mode": "equals", "text": "Example Employer"},
    "amount_exact": "2500.00",
    "category": "income.salary"
  },
  {
    "payee": {"mode": "equals", "text": "Example Employer"},
    "file_categories": [null],
    "effective_from": "2024-10-01",
    "category": "[Example 401k]",
    "note": "the blank paycheck line is the 401(k) contribution from October 2024"
  },
  {
    "payee": {"mode": "contains", "text": "card autopay"},
    "file_account": "Everyday Checking",
    "category": "[Example Card]"
  },
  {
    "payee": {"mode": "contains", "text": "card autopay"},
    "file_account": "Example Card",
    "category": "[Everyday Checking]"
  }
]
```

The first leaves the employer's small reimbursements where the file has
them and reports them as `left_out_by_amount`; the second leaves the earlier
rounding lines and reports them as `left_out_by_dates`. The last two report
`"paired_lines": 1, "most_days_apart": 2, "unpaired_lines": 0` each when
checking pays on the 3rd and the card shows the payment on the 1st: one
transfer, booked on the 1st, not two.

The commit returns the same `category_overrides` numbers and records them, with
each entry as you wrote it and its note, in the import's audit entry. Every row
an entry decided also carries its own audit entry (`transaction.import_override`)
naming the entry, so the reason for a category can be read from the row.

### Overrides never import a row twice

A row's identity is the file's own content, never the category it lands in. So
changing, adding or removing entries and importing the same file again creates
nothing, and it does not rewrite the rows already imported either:
`already_imported` says how many matching rows will be left exactly as they
are. The one exception is an `[account]` entry: a matching row an earlier
import holds becomes the transfer, absorbed into it once, as a staged import
completes a one-leg row; `already_imported` counts it too. To correct rows
that are already in the ledger, edit them or
[apply a rule to history](../../how-to/rules/#applying-a-rule-to-history).
A row an entry decided counts as categorized by you, like a row that kept its
file's category: a rule applied to history leaves it alone unless you ask it
to change your own choices too.

Entries are a decision about one file. They are not turned into rules: to have
the same judgement apply to future bank transactions, [write a rule](../../how-to/rules/)
against the payee as your bank words it.

Every target in the request (`category_map`, the entries,
`left_out_category`) is checked before anything is written: a path under
`equity` (Purser's own accounts), an account, or a new category outside
`income` and `expenses` is a 422 naming the entry, at once, not after the
commit has planned the file. The preview takes the same `category_map` and
checks it the same way.

## Balance adjustments

A register reconciled by plugging, and every Quicken file, holds lines that do
not record money spent or received but only set or correct a balance: a loan's
first balance and its payoff, a reconcile plug, a brokerage account's cash
plug, a vehicle's change in value, an account zeroed when it closed. Quicken
files them under its category `Adjustment`. Imported under that category they
are spending or income: a mortgage entered at 500,000.00 reads as a year with
half a million of spending, and its payoff as negative spending in another.

Name such categories in `balance_only_categories`, in the preview and the
commit alike:

```json
{
  "content": "...",
  "account_map": {"Everyday Checking": "assets.checking", "Mortgage One": "liabilities.mortgage"},
  "balance_only_categories": ["Adjustment"]
}
```

Their lines go to Purser's one balance-adjustments category,
`expenses.reconciliation_adjustments` (named **Reconciliation Adjustments**),
the same category a [reconciliation](../../how-to/reconcile-an-account/) posts its
difference to. That category corrects the record of a balance, so it is
**never spending or income**: no spending total, budget, category total or
income-against-spending figure counts it, and the reports that would hold it
show it on its own line instead (see
[Categories](../../explanation/categories/#balance-adjustments)). Each line
stays a transaction on its own date, so every account's balance is exactly
what the file says on every date. Opening balances the file marks as such
still go to the account's opening balance, as before.

- **One line at a time.** An entry of `category_overrides` that matches a line
  decides it first: with another category it keeps the line out, with
  `"balance_only": true` (instead of `category`) it sends a line of any
  category there. That is how a duplicate deposit the source cancelled with a
  reconcile plug follows the plug: both lines are then balance adjustments,
  and the pair nets to zero outside income and spending.

  ```json
  {
    "payee": {"mode": "equals", "text": "Example Employer"},
    "amount_exact": "1500.00",
    "effective_from": "2024-02-01",
    "effective_to": "2024-02-01",
    "balance_only": true,
    "note": "entered twice; the plug on 2024-02-28 cancels it"
  }
  ```

- **A split row's lines** are decided one by one: an `Adjustment` line of a
  split is a line of that split in the balance-adjustments category.
- **The preview shows what leaves spending** before you commit, and the commit
  reports the same numbers:
  - `balance_only`: per file account, year and file category, the lines and
    their total that go there, and `already_imported` for those an earlier
    import holds (at most 20,000 such rows: a request that would list more is
    refused, before anything is written, with what to change; a Quicken data
    file imported with its investment accounts in one request counts each
    half by itself, so its list can hold 40,000);
  - `balance_only_largest`: the largest such lines, so you can see which are
    worth fixing in the source;
  - `balance_only_pairs`: a balance adjustment on one account and an equal and
    opposite line on another account (another adjustment, or a line without a
    category) dated at most a week apart. That is usually a transfer between
    the two accounts that was never entered as one: fix it in the source, or
    send both lines to each other's account with `[Account]` overrides, and
    neither stays a balance adjustment;
  - `balance_only_unused`: a category you listed that no line of the file has
    (a misspelling shows here);
  - `category_summary` shows the lines moving to the balance-adjustments
    category.
- **A name goes in one list:** a category in both `category_map` and
  `balance_only_categories` is refused. Mapping a category to
  `expenses.reconciliation_adjustments` in `category_map` does the same thing.

The fewer balance adjustments the better: each one is a place where the
source's record and the real money disagreed. Clean up what the preview's
pairs and largest lines point at, and keep the option for the rest.

### Rows an earlier import booked elsewhere

A row's identity never depends on its category, so importing the same file
again with `balance_only_categories` creates nothing and does not move the
rows already there: the preview counts them under `already_imported`, and they
stay in the category they were booked to, counted as spending. To move them,
[replace the earlier import](#replace-an-earlier-import) (retire it, then
import the file again with the option), or recategorize the rows to
**Reconciliation Adjustments** (one by one, or with a
[rule applied to history](../../how-to/rules/#applying-a-rule-to-history)).

A category of your own that happens to be called "Adjustment" or
"Adjustments" (`expenses.adjustment`, say) is not affected: only
`expenses.reconciliation_adjustments` is left out of spending.

## CSV specifics

`/import/csv` auto-detects two layouts by header row: an **Amex activity export**
(`Date, Description, Amount`) of flat rows into a single account, and a
**Quicken CSV export** (`Date, Payee, Amount[, Category, Memo, Account, Clr,
Scheduled]`) where an `Account` column groups file accounts, a bracket
`Category` is a transfer, and the `Clr` (or `Cleared`) and `Scheduled` columns
drive the rules in the next section. When neither header matches, supply an
explicit `column_map` (`date`, `amount` and `payee`, plus optional `memo`,
`category`, `account`, `cleared` and `scheduled`); until then the preview
returns `422 csv_layout_unrecognized` with the detected columns so a UI can
offer a mapping form. Amounts are parsed as `Decimal` only (accountant
negatives like `(1,234.56)` are read; float-looking garbage is a clear 422).
CSV has no opening-balance convention, so mind any offset against a known
statement balance. A QIF opening balance (a row whose category is its own
account, `L[Checking]`) books against the system account
`equity.opening_balances`, never as income or spending. Imports by earlier
versions of Purser booked it to the category `income.opening_balances`;
`purser admin move-opening-balances` moves those rows (see the
[CLI reference](../../reference/cli/#purser-admin-move-opening-balances)).

## Reminders and the cleared flag

Quicken can include **reminder** rows in a CSV export: upcoming bills and
deposits its register shows ahead of time, flagged in a `Scheduled` column.
They are not history. The planner skips them, counts them `skipped_scheduled`
in both the preview and the commit, and never creates a row for them — model a
recurring bill as a [schedule](../../how-to/schedules-and-bills/) instead.

The file's **cleared flag** decides each remaining row's status:

- QIF reads the `C` field: `*` or `c` is cleared, `X` or `R` reconciled, and
  no `C` means uncleared. CSV reads the `Clr` or `Cleared` column, ignoring
  case: `c`, `R`, `*`, `X`, `Y`, or the words cleared, reconciled, yes or true
  mark a cleared row; blank, `N`, `U`, or the words uncleared, no or false mean
  uncleared. Any other value is a `422`, never a guess.
- The flag counts **per file account**. In an account that marks at least one
  row cleared, an unmarked row is uncleared. An account with no marks at all —
  any bank-generated export, or a Quicken cash account nobody reconciles —
  carries no clearing information, so all of its rows count as cleared and
  import exactly as they always did. The same goes for a CSV with no cleared
  column.
- Cleared rows land `posted`. **Uncleared rows land `expected`** and are
  counted `uncleared`: the bank has not seen them yet (an uncashed check), so
  they stay out of the balance — which keeps the
  [balance-drift check](../../how-to/simplefin/#watch-accounts-converge) comparing
  like with like — appear in the [forecast](../../explanation/forecasting/) (an
  overdue one lands today), raise `bill.late` like any unmatched expectation,
  and the [matcher](../../explanation/matching/) matches them when the bank's
  posted transaction arrives. They never land `pending`: a feed sync voids any
  imported pending row it no longer lists, wherever that row came from.
- A transfer lands `expected` only when no leg in the file is cleared; once
  either bank has seen it, it posts. A split transfer's one-leg entry follows
  its own leg, and opening balances always post.

The preview's counts show both numbers before you commit, and the Import
page's Review spells them out.

**Old uncleared rows.** A file whose owner never reconciled, or did so long
ago, carries years of finished transactions that were never marked cleared;
landing them `expected` would fill the forecast and understate balances.
`uncleared_older_than` decides them, for the whole request, and
`account_options[name].uncleared` for one account, exactly as for a Quicken
data file:

```json
"uncleared_older_than": {"before": "2026-01-01", "action": "post"}
```

`post` lands the uncleared rows dated before `before` (or more than `days`
before today) posted, as the register's own balance counts them, and the
preview and result count them `old_uncleared_posted`; `leave_out` does not
import them (`skipped_old_uncleared`); an account's own `"action": "expected"`
keeps the request-wide rule off it. Without a rule every uncleared row lands
`expected`, however old. The preview's `suggested_request` posts those more
than 90 days old, as a date you can change, when the file has any; a file
without cleared marks gets no rule. A posted old row is booked like a
cleared one, so for an account a bank feed covers its
[cutoff](#cutoffs-manual-owns-the-past-the-feed-owns-the-present) still
decides what the file and the feed each bring.

When a later export **marks** a row cleared that an earlier import left
`expected`, the commit posts that row in place instead of adding another, and
the preview and the result count it `promoted` (once per leg for a transfer,
which promotes when any of its legs is now marked). Only a mark promotes: an
account with no marks carries no clearing information, and neither does a CSV
without a cleared column. Promotion is limited to accounts without a feed — on
a feed-connected account the [matcher](../../explanation/matching/) matches the row
to the bank's posted transaction when it arrives, and posting it from the file as
well would count that charge twice. Schedule instances and bank transactions are never
touched. Anything still expected can be posted by hand
(`POST /transactions/{id}/post`) or voided. On an account without a feed it is
also listed under **Not cleared** and when you
[reconcile](../../how-to/reconcile-an-account/#an-account-with-no-bank-feed):
ticking it posts it and marks it cleared. Once you have posted it yourself, a later
file no longer changes it: tick it when your statement shows it.

## Idempotency

Both formats are content-hash idempotent over a shared `qif:` namespace. Re-run
any import, or interleave manual imports with SimpleFIN syncs on one account, and
you get **zero** new rows — the same history in either format dedups, expected
rows included, and a reminder stays skipped.

Identical rows are not duplicates. Two coffees on the same day at the same
price are two rows in the file and two in the ledger: the second identical row
in a file is the second **occurrence** of that content, an identity of its own.
The count restarts in every file, so re-importing the file — or a later export
that overlaps it — lands on the same identities and adds nothing. The same
holds for transfers: two identical same-day transfers are two transfers, and so
is a same-day round trip between two accounts. If an older import left only one
row for such a pair, the next file that carries the pair adds the missing one,
once.

Both formats are raw-first: the verbatim upload is archived to `raw_fetches`
before any ledger write, and re-uploading an identical file archives nothing
new.

## Size limits

Three limits bound what one import, preview or commit, can cost the server.
Over any of them, the request is refused with 422 before anything is written,
in words that say what to change. Under all of them, the costliest request
measured, on a busy 16-core host, was a preview that took between about one
and a half and two minutes and about 1.6 GiB above an idle server: 250,000
rows in each of two accounts that override entries send to each other with
`within_days` at its widest (14), the two sides dated days apart, or no line
finding its opposite amount. With the two sides on the same day it took about
48 seconds. The memory does not depend on how long the amounts are: it is
about 1.6 GiB whenever each pair has its own amount. 250,000 rows of two split
lines each to another account took about 30 seconds and 1 GiB. A slower host
takes longer; a typical file costs far less.

- **Rows.** A file takes at most 500,000 rows (`PURSER_IMPORT_MAX_ROWS`; see
  [Configuration](../../reference/configuration/)), a split row counting one
  for each of its lines. That is more than a 32 MiB QIF of typical rows holds:
  decades of history for a household's accounts fit in one file. A bigger one
  is refused as soon as the reader passes the limit. A QIF or CSV file counts
  the rows of every account it holds, mapped or not, so one over the limit has
  to be exported in parts: some accounts, or a range of years, at a time. A
  Quicken data file counts only the accounts the request imports, so you can
  leave some out of `account_map` with `null` and import them in a second
  request. The parts can overlap: rows an earlier import brought in are
  skipped.
- **Accounts, categories and tags.** A file may name at most 2,000 accounts (in
  `!Account` blocks, an account column, or as `[Account]` transfer targets),
  20,000 categories and 20,000 tags. A tag's name has at most 500 characters.
  In a request, `account_map` and `account_options` take at most 2,000 entries,
  `category_map` at most 20,000. Real files name dozens of accounts, so these
  are fixed, not settings.
- **Override matching.** With `category_overrides`, every line is checked
  against the entries whose payee text its payee contains. One import checks
  at most 10,000,000 such (line, entry) pairs
  (`PURSER_IMPORT_MAX_OVERRIDE_CHECKS`); the count is made before any
  matching. Real use stays far below it: 300,000 lines with dozens of entries
  that each name a merchant count about one or two pairs a line. The count is
  cautious: it counts the payees that contain an entry's text anywhere, as
  letters, so a very short or very common text (a single letter, a word most
  payees share) counts in most lines even where it cannot match. It is reached
  by many entries like that, or by many entries whose text the same payees
  contain, such as hundreds of entries for one payee that differ only by
  amount or dates. Use fewer or longer such entries (one entry can take every
  amount and date of a payee), import the file in parts, or raise the limit on
  the server.

Setting either limit to `0` turns it off and reopens the cost it bounds: with
no row limit, a request's memory grows with its rows up to the request size
limit; with no check limit, override matching can cost the rows times the
entries again.

## Replace an earlier import

Say you imported years of history from a text export, spent months correcting
it (recategorized rows, payments converted to transfers, reconciliations, an
opening balance typed by hand), and now have a better source, such as the
Quicken data file. Importing it on top would count the old rows and their
plugs twice. Remove the old import with everything built on it first, then
import the better data. Back up first (`pg_dump`). Every command below is a
dry run until you add `--apply`. An apply prints its plan, plans again once
it holds the ledger, and refuses if that plan differs from the one it
printed; it is not compared with a dry run you ran earlier, so read what
the apply prints.

1. **List the batches.** `purser admin purge-retired-rows --all-accounts`
   lists every import batch, oldest first, with its date range, the accounts
   it touches and the import that wrote it. Copy the old import's timestamp.

2. **Dry-run its removal** with everything derived from it:

   ```bash
   purser admin purge-retired-rows --all-accounts \
       --batch 2026-03-04T18:22:05.123456+00:00 --include-corrections --unlink
   ```

   Read the report:

   - how many rows go: the import's rows, every correction made to them
     (`--include-corrections`) and the transfers linked from them. The
     opening balances the import booked, and the cash rows of a Quicken
     data file's investment accounts, are the import's own and go with it;
     the share counts and prices it recorded stay;
   - the rows a person or an agent corrected: those choices are lost;
   - the rows on other accounts that come back because a removed transfer or
     split held them (`--unlink`). An imported one names its batch: if it
     belongs to the same old import, add that batch with another `--batch`;
   - the transfers that had absorbed a row of the old import (made from
     another account's row, such as the card's bank transaction for a payment from
     checking), each with the account, date and amount of the leg the old row
     backed. Those reverted go back to the rows they were made from
     (`--unlink`), so the better import counts that money once. Those that
     **stay** say why and what to do: a transfer you entered as one is
     removed with `--row` (step 4) if the new data carries it, one another
     import brought whole goes with that import's batch;
   - the transfers that **stay** with a leg on an account you are clearing
     that no row ever backed, dated inside the removed rows' dates: Purser
     made them from the other account's row (the card's bank transaction for a
     payment from checking, by a conversion or a transfer rule) or someone
     typed them. They are not derived from the old import, so it leaves them,
     but the better import brings that side of the money again. Each names
     the account, date and amount and what to do if the new data carries
     that side: unlink a transfer Purser linked, give a converted one a
     category, remove a typed one with `--row`;
   - per account, how much the balance changes, what the starting balance
     becomes, and whether the comparison with the bank changes.

   A long list prints its first 10 entries and says `showing 10 of N`; add
   `--full` to see every one. Do not apply it yet.

3. **Void the reconciliation adjustments made on top of the old import.**
   Each one was computed against the old rows, and the removal leaves them
   (it refuses to delete one, and names it, if you select it). In each
   account's register, void every "Balance reconciliation" row dated in the
   old import's period, or have an agent call
   `void_transaction` for each. A house's or a loan's value change from a
   reconcile is undone with **Undo** instead. After step 7, reconcile those
   statements again, oldest first (see
   [Reconcile an account](../reconcile-an-account/#reconcile-oldest-first)).

4. **Remove the old opening rows and manual transactions** that stood in for that
   history: an opening balance under `income.opening_balances`, a
   counter-entry, a patch row. Name each by id (the one the register shows
   is fine); a row someone later corrected needs `--include-corrections`:

   ```bash
   purser admin purge-retired-rows liabilities.card --row <transaction-id> --row <transaction-id>
   ```

   Dry-run, then re-run with `--apply`.

5. **Apply the import's removal**: run step 2's command again, check that it
   reports what you read before, and add `--apply`. Purser can stay up: the
   apply holds every other write to the ledger (a sync, an import, an edit)
   until it commits, and refuses with nothing changed if one keeps the
   ledger busy for 30 seconds. A write that meets it waits; rarely (a write
   that already holds a payee or an inbox card the apply removes) Postgres
   stops one of the two with a database error instead, and that one is
   simply run again.

6. **Check the comparison with the bank.** In step 2's report, an account
   with a starting balance from the bank says `bank comparison: unchanged`:
   its starting balance grew back by what was removed before it, so every
   balance from its first bank transaction on is what it was. Confirm it under
   **Settings -> Connections** (the **Compared with Purser** column) or
   `GET /connections/{id}/discovered`: each such account reads as it did
   before. An account without a starting balance now shows the removed
   history's sum as a difference; the new import brings it back.

7. **Import the better data**: preview it, read the preview (and, for a
   Quicken data file, its reconciliation report), then commit. Then reconcile
   again the statements whose adjustments you voided in step 3, oldest
   first.

The commands are described in the
[CLI reference](../../reference/cli/#purser-admin-purge-retired-rows).
