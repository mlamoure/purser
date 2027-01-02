---
title: Move from Quicken for Mac
description: Import everything in Quicken for Mac, closed and investment accounts included, by reading its data file directly, and check the result against Quicken with a reconciliation report.
---

Quicken for Mac keeps a whole file in one database: every account, open or
closed, every register row with its payee, memo and cleared state, every
split line with its category, and an exact link between the two sides of
every transfer. Purser reads that database directly, so one import brings
your history across and a report tells you whether each account's balance
matches what Quicken shows.

The import runs on the same planner as the
[QIF and CSV imports](../import-qif-csv/): a read-only preview, then a
commit; per-account cutoffs, sign inversion, split transactions, the cleared
flag and content-hash idempotency all apply here unchanged, and that page
explains them. This page covers what is specific to Quicken.

## Why not an export

Current Quicken for Mac has no QIF export. Its File > Export menu offers two
transfer formats for other Quicken products and, per register, a CSV. The CSV
is a list of what the register displays, and it loses things the data file
has:

| | CSV export | Data file |
| --- | --- | --- |
| Accounts | the registers you export, by name | every account, with its type, and whether and when it was closed |
| Transfers | the other account's name | the exact row on the other side, even when the two sides carry different dates |
| Split rows | one row with the total | every line with its category, and transfer lines |
| Opening balances | an ordinary row | marked as the opening balance |
| Reminders | mixed in with the register, flagged | separate, never imported |
| Investment activity | rows without their kind | separate: imported as holdings, prices and cash by the investment half |

The data file is the complete source. If you already imported a CSV export,
see [If you imported a CSV export first](#if-you-imported-a-csv-export-first).

## 1. Find the data file

A Quicken file such as `Example.quicken` is a folder that Finder shows as one
item. In Finder, right-click it and choose **Show Package Contents**: the
database is the file named `data` inside. It is typically tens to a few
hundred megabytes.

**Quit Quicken first**, then copy the whole `.quicken` item and work on the
copy. Copy the whole item, not just `data`: if Quicken left a `data-wal` file
beside it, that file holds the most recent changes. Purser opens the file
read-only, never changes it and never creates a file next to it. A file
Quicken is writing can be read half-updated, so Purser refuses one that is
locked or has a `data-journal` beside it, and when it finds a `data-wal` it
reads a private copy that includes it and says so in a warning.

Purser treats the file as data and never as instructions: it reads only the
tables and columns it knows (for the registers and for the investment accounts
alike) and runs nothing stored in the file. A file that defines a view, or in
which one of those tables is something else (a virtual table, a computed
column), is refused as one that "is not a Quicken for Mac data file Purser can
read", and so is one that holds a value larger than 16 MiB, a name longer than
1,024 characters (a payee, an account or its currency, a security or its
symbol, a category or its whole path), a tag's name longer than 500 characters,
more than 20,000 categories or a category nested more than 32 levels deep, or whose tables take longer to read
than a minute plus a second per MiB of its size. A row dated before 1900 or
after 2100 is counted as unreadable and not imported.

### What reading the file costs

Purser reads the file in its own process, and the memory it needs follows the
file's rows, not its size: about 1.4 KiB per register line, held for as long
as the preview or the import runs. Most of a file Quicken writes is free space
and attachments: one real file of 58.8 MiB holding 27,577 transactions was
read in 1.3 seconds using less than 75 MiB, and its whole import peaked at
about 670 MiB in the container. The worst case is a file that is all rows, at
about 19 times its size: a synthetic 28 MiB file of 400,000 rows took about
520 MiB and 7 seconds to read. Importing needs more memory than reading, so
for a history of hundreds of thousands of rows give the container well over 1
GiB (on Kubernetes, the chart's `api.resources.limits.memory`). If the
container runs out of memory while reading or importing, the server stops and
restarts and nothing is imported. A file whose rows need more than the fixed
256 MiB Purser allows SQLite itself (about 250 MiB of rows) is refused with
code `too_large`.

If the file has a password, remove it in Quicken first (a password encrypts
the file) and set it again afterwards.

## 2. Preview

There are three ways in. All run the same import.

**In the web app**, open **Import** and drop the `data` file there (the
first-run wizard's import step is the same page). It previews the file, starts
from the preview's `suggested_request`, and asks you only what that request
cannot decide: a match to confirm, a Quicken type Purser does not know, a feed
account whose cutoff leaves money out, a category whose name cannot become
one, an investment security without a ticker. Review shows what the commit
will do, from a preview of the whole request, and the result checks every
account against Quicken's year-end balances. The file is uploaded for each
preview and for the commit, and nothing is kept on the server between them:
twice before the first step (the file as it is, then the suggested request,
whose preview says what it still needs, such as a symbol for a fund without a
ticker), again for Review if you changed something, and once for the commit.
If you choose a different Purser account, the old cutoff goes away. The rule
for old uncleared rows stays. If the new account has a feed, Purser takes its
suggested cutoff and counts the file again before showing Review. For a token without the admin scope (a member's, or an agent's
read and write token), the suggestion leaves the investment accounts out with
a `review` note and keeps the investment part, and the page says to ask an
admin for them; such a token may still map one to an existing brokerage
account whose holdings Purser tracks, and that account's holdings and cash are
imported. The preview's and the result's
`new_transactions` count every transaction the import adds, the investment
accounts' cash rows included. The rest of this page explains each choice the
page offers; the page and the API are one import.

**On the machine where Purser runs**, with the file copied there:

```bash
docker compose cp Example.quicken/data purser:/tmp/quicken-data
docker compose exec purser purser import-quicken /tmp/quicken-data \
  --write-request /tmp/quicken-request.json
```

These commands, and the Helm ones below, copy `data` alone, so Purser cannot
see a `data-wal` or `data-journal` left beside it in the item. Before you run
them, look inside your copy of `Example.quicken`: if it holds either file,
Quicken was running or did not quit cleanly. Open Quicken, quit it, and copy
the item again. If a `data-wal` is still there, copy it in beside the data
file under the same name with `-wal` added
(`docker compose cp Example.quicken/data-wal purser:/tmp/quicken-data-wal`),
and the command reads both and says so in a warning.

Without `--apply` this is a dry run: it prints every account with what would
be imported and the file's balance at each year end, changes nothing, and
`--write-request` writes a starting request you can edit. In it, each account
is mapped to the Purser account its suggested path or its name already finds
(with the cutoff the preview suggests when a feed covers that account, see
[Cutoffs](#cutoffs)), and set to be created otherwise. A name says only that two accounts are
called alike: when the Quicken account is closed and the Purser one open (a
card closed years ago in Quicken and today's card in Purser often share a
name), the request does not map them. It sets the Quicken account to be
created at its suggested path (or leaves it out, `null`, when that path is the
Purser account's own) and says so in a `review` list in the file (after the
register accounts' settings) and in the command's output; map it to the
Purser account yourself if they are one account, and delete the note. When
the Purser account is closed, it takes no new rows: the request maps to it
only when the import would write nothing there (a re-import of rows it
already holds); otherwise it leaves the account out of `account_map` with a
note, for you to reopen it, create another account or leave this one out. The
same notes name a Quicken account no path can be made from and a category
whose name cannot become one: the commit refuses the request until you decide
each. An account closed in Quicken whose uncleared
rows would land expected gets a rule posting them, and so do rows of any
account older than 90 days (`uncleared_older_than`, a date you can change; see
[Old rows that never cleared](#old-rows-that-never-cleared)); `close_closed`
is on, so accounts Quicken closed are closed once they hold nothing; and a
Quicken category whose last name part is the name of exactly one of your
categories goes there ("Auto:Fuel" to your "Fuel"). This is the preview's
`suggested_request`, the same request the Import page starts from. See the
[CLI reference](../../reference/cli/#purser-import-quicken). An account whose
Quicken type Purser does not know is left out (`null`) for you to decide:
replace it with a `create` entry that names a type, or map it.

The request is written inside the container, which has no editor, and files
under `/tmp` are lost when the container is recreated. Copy it out to edit it
(step 5 copies it back):

```bash
docker compose cp purser:/tmp/quicken-request.json .
```

`docker compose cp` keeps a file's owner and permissions, and Purser runs as
UID 999 inside the container, so it cannot read a file you copy in that only
its owner may read. If your copy of `data` is such a file, make it readable
first: `chmod a+r Example.quicken/data`.

**With the [Helm chart](../kubernetes-helm/)**, the API pod's `/tmp` is 512 MiB
by default, and the API accepts an upload of up to half of it. For a larger
file, raise `tmpSizeLimit` to more than twice the file's size first and wait
for the pods to restart with it; then copy the file in, run the dry run in the
pod and copy the request out:

```bash
helm upgrade purser charts/purser --reuse-values --set tmpSizeLimit=2Gi
kubectl exec -i deploy/purser-api -- sh -c 'cat > /tmp/quicken-data' < Example.quicken/data
kubectl exec deploy/purser-api -- purser import-quicken /tmp/quicken-data \
  --write-request /tmp/quicken-request.json
kubectl exec deploy/purser-api -- cat /tmp/quicken-request.json > quicken-request.json
```

`deploy/purser-api` picks one pod; with more than one API replica, name one
pod in every command so they all reach the same `/tmp`.

**Over the API**, as a file upload:

```bash
curl -sS -H "Authorization: Bearer $PURSER_TOKEN" \
  -F file=@Example.quicken/data \
  -F 'request={"account_map": {}}' \
  https://purser.example.com/import/quicken/preview
```

`POST /import/quicken/preview` and `POST /import/quicken` take
`multipart/form-data`: the data file in `file`, the options as JSON text in
`request`. Both need **read and write** scope: read because they answer
with what the ledger holds, write, the preview too, because the file goes on
the server's disk while it is read (it is deleted before the answer). An
upload is the `data` file alone, so if a `data-wal` existed beside it the
preview warns that recent changes may be missing (it cannot tell whether one did, so it warns for every write-ahead-log file). The upload may be as large as
[`PURSER_QUICKEN_MAX_FILE_BYTES`](../../reference/configuration/) (1 GiB by
default); a reverse proxy in front of Purser has its own body limit and
timeout, which is the usual reason to prefer the command for a large file.
Purser reads the upload from a temporary file and deletes it before it
answers.

The preview lists, per Quicken account:

- `quicken_type`, the `suggested_type` Purser would give it, and a
  `suggested_path`;
- `existing_account`, the Purser account that path, or the account's name,
  already finds (`match` says which), with `review`, a sentence when one of
  the two is closed and the other open: a suggestion to confirm, which the
  starting request does not map;
- `closed` and `closed_on`;
- `first_date`, `last_date` and `transactions`, its row count;
- `default_cutoff` and `cutoff_check`, when a feed already covers the
  account (see [Cutoffs](#cutoffs));
- `found_created`, when a `create` entry finds the account an earlier run of
  the same request created;
- `counts`, exactly what the commit will do with its rows.

And per Quicken category (`category_details`): how many lines use it, their
total, its Quicken `kind` and the category path it resolves to, with
`exists: false` on a path the commit would create, and `existing_category`,
the one category of yours with the same name as its last part, when its own
path does not exist yet.

`suggested_request` is the request to start from: the one you sent, with
what it does not say filled in, as `--write-request` writes it, less your
`category_overrides` (they name payees, which a preview never echoes: send
them with it). Send
`"investments": {}` in the first preview's request to have it name the
investment accounts too.

Read `warnings` before going on. Each has a `code`, a `count` and a sentence
saying what to do:

| Code | What it means |
| --- | --- |
| `unreadable_rows` | rows with no usable date, amount or account; not imported, and no account can be named for them |
| `deleted_rows` | rows Quicken keeps as deleted; not imported, and not in any Quicken balance |
| `off_noon_dates` | rows whose date is stored at an unusual time of day; read as the UTC calendar day, possibly one day off |
| `amount_mismatches` | rows whose lines do not add up to the row; the row's amount is kept |
| `unknown_account_types` | accounts of a Quicken type Purser does not know; no type is suggested |
| `duplicate_account_names` | accounts that share a name; the later ones are shown as `Name (number)` |
| `unlinked_transfers` | transfers with no row on the other side; imported one-sided, as Quicken counts them |
| `tags_not_found` | Purser cannot tell from this file which transactions its tags are on; everything else is imported, without [tags](#tags) |
| `category_map_unmatched` | names in the request's `category_map` that match no category in the file, so they do nothing; not checked when the request has `investments` |
| `wal_standalone`, `wal_copied` | the file is a write-ahead-log database; see step 1 |
| `overlapping_import` | rows this import adds fall in months whose Purser account already holds rows there, and those months would then not match the file; see [If you imported a CSV export first](#if-you-imported-a-csv-export-first) |

The import goes ahead with warnings. The same list is in the commit's
result.

## 3. Map accounts and categories

`account_map` says where each Quicken account goes:

```json
{
  "account_map": {
    "Example Bank Checking": "assets.checking",
    "Example Card": {"create": {}},
    "Example Old Card": {"create": {"name": "Old card", "path": "liabilities.old_card"}},
    "Example Wallet": null
  },
  "category_map": {"Food:Groceries": "expenses.groceries"},
  "account_options": {"Example Bank Checking": {"cutoff": "2026-01-01"}},
  "close_closed": true
}
```

- a path or id maps it to an account Purser already has;
- `{"create": {...}}` creates the account at commit, with the suggested
  name, type and path unless you give others. This is how closed accounts
  come across in the same request. Run the same request again and the entry
  finds the account its first run created (`accounts_found` in the result)
  instead of being refused; a `create` at a path that holds an account the
  import did not create for that Quicken account is still refused;
- `null` leaves the account out. Transfers into it import as one-leg rows on
  the other side, in the uncategorized category unless you give the account a
  `left_out_category` (below), until a later run maps it (see
  [Importing in stages](#importing-in-stages));
- an **investment account** (brokerage, retirement, deferred compensation)
  is mapped here too when you bring its history across (see
  [Investment accounts](#investment-accounts)): this half then writes both
  sides of every transfer between it and a register, and the investment half
  writes everything else of the account. Its own rows are counted
  `skipped_investment` here. Left out, transfers with it import as one-leg
  rows on the register side, until a later run maps it (see
  [Importing in stages](#importing-in-stages)).

Every other account must be in the map, or the commit names the ones that
are missing. An account whose Quicken type Purser does not know has no
suggested type (`suggested_type` is null): `{"create": {}}` is refused for it
until you add a `type`. An account that holds investment transactions counts
as an investment account whatever its type is called.

An unmapped category is created under its Quicken name, beneath `income` or
`expenses` as its Quicken kind says (a category without one goes by its total:
`income` when its rows bring money in overall). All its rows land there, so a
refund in a spending category nets against the spending; `suggested_path` is
that path, which you can put in `category_map` or change. A `category_map`
entry of `null` means "No category": each line goes to `expenses.uncategorized`
or `income.uncategorized`, by its sign, without payee memory, and the
placeholders are never listed among the categories the import creates.

A Quicken file often carries catch-all categories. `category_overrides`
sends the rows, or the split lines, of a payee to another category before
they are written, exactly as for QIF and CSV: see
[Fix categories before you import](../import-qif-csv/#fix-categories-before-you-import).
`category_details` describes the file's own categories; what your overrides
move is in `category_summary`. A category whose name cannot become a path
carries an `error` there: map it in `category_map`, or the commit refuses the
import and says which. So does a `category_map` entry the commit would
refuse (an account, a path under `equity`, a new category outside `income`
and `expenses`): the commit refuses it before it reads or writes anything.

### Balance adjustments

Quicken files every entry that only sets or corrects a balance under its
category `Adjustment`: a loan entered with its balance, a loan zeroed when it
was paid off, a reconcile plug, a brokerage account's cash plug, a vehicle's
change in value. Imported under that category they count as spending and
income, a mortgage's first balance as a year of spending. Name the category
in `balance_only_categories` and they go to Purser's one balance-adjustments
category, `expenses.reconciliation_adjustments`, which is never spending or
income, each still a transaction on its date, so every balance is still the
file's:

```json
{
  "account_map": {"Example Bank Checking": "assets.checking", "Mortgage One": {"create": {}}},
  "balance_only_categories": ["Adjustment"]
}
```

Before you commit, the preview's `balance_only` lists per account and year how
many lines and how much money that is, `balance_only_largest` the largest
lines and `balance_only_pairs` adjustments that look like a transfer between
two of your accounts (worth fixing in Quicken, or with `[Account]` overrides).
`category_details` shows `Adjustment` with `balance_only: true`. It applies to
the investment accounts' cash rows too (their half reports its own, also
merged into the top-level lists). Opening balances Quicken marks as such
still go to the account's opening balance. Overrides can send a single line
there, or keep one out: see
[Balance adjustments](../import-qif-csv/#balance-adjustments), which also says
what to do about rows an earlier import already booked as spending.

### Transfers Quicken did not link

A line categorized `Transfer` (or `Transfer:Credit Card Payment`) with no
link to another account's row imports as an ordinary row with that category.
When you know which account the money went to, send it there with an
override whose `category` is that Quicken account's name in brackets:

```json
{"category_overrides": [
  {"payee": {"mode": "contains", "text": "card payment"},
   "file_categories": ["Transfer:Credit Card Payment"],
   "category": "[Example Card]"}
]}
```

The matching rows and split lines become transfers to `Example Card`, as if
Quicken had linked them: a row of the opposite amount in that account's
register, sent back the other way by its own override and dated up to
`within_days` away (5 by default, the transfer auto-link window; each bank
posts the payment on its own day), pairs with it into one transfer, booked on
the earlier date; with none, the transfer books both sides. The preview's
entry says how many lines paired and which did not
(`paired_lines`, `unpaired_lines`, `unpaired_dates`).
Send a line to an account its register already holds as its own row only
together with that row, or the money is counted twice in that account. An
account left out takes the line as a one-leg row. Lines Quicken did link are
never touched. A row an earlier import booked under a category is never
booked again: the transfer is completed from it, the row absorbed into it as
a later run completes a one-leg row (see
[Importing in stages](#importing-in-stages)), so the money moves once. The preview's `category_overrides`
entry counts the lines, as for any override. An entry can also be limited
by the line's amount and the row's dates (`amount_exact`, `amount_min`,
`amount_max`, `effective_from`, `effective_to`), as for QIF and CSV.

### Transfers into accounts left out

The one-leg rows of transfers into an account you leave out (an investment
account, or one mapped to `null`) land in the uncategorized category. Give
that account a category for them:

```json
{"account_options": {"Example Brokerage": {"left_out_category": "expenses.investing.contributions"}}}
```

A category that does not exist is created under `income` or `expenses`. It
decides only where those rows land, never their identity, so a later request
without it, or with another, imports nothing twice.

### Cutoffs

Set a `cutoff` for an account a feed already covers, so the import brings
only what is older. The preview suggests the date of the first row Purser
holds on the account from any source but a file import: usually the first
bank transaction, earlier when you entered a row by hand before the feed began.
Quicken stores downloaded transactions on the bank's date, the date the feed gives
them, so a cutoff any earlier leaves out transactions that no feed will deliver, and
one any later books the file's rows beside rows Purser already has. The
investment half suggests the same date for an investment account's cash.
`cutoff_check` puts numbers on the choice:

```json
"cutoff_check": {
  "first_feed_date": "2026-04-15",
  "file_balance": "-300.0000",
  "ledger_balance": "-300.0000",
  "choices": [
    {"cutoff": "2026-04-15", "suggested": true, "requested": false,
     "file_balance": "-300.0000",
     "left_out": {"rows": 0, "total": "0.0000"}, "overlap": {"rows": 0, "total": "0.0000"}},
    {"cutoff": "2026-04-12", "suggested": false, "requested": false,
     "file_balance": "-250.0000",
     "left_out": {"rows": 2, "total": "-50.0000"}, "overlap": {"rows": 0, "total": "0.0000"}}
  ]
}
```

`file_balance` is Quicken's balance on the day before the first bank transaction and
`ledger_balance` Purser's on that day, before this import (a starting balance
from the bank, for example). When they agree, the first bank transaction's date
leaves nothing out. Per candidate, `left_out` is what lies between that
cutoff and the first bank transaction, booked by neither the import nor the feed,
and `overlap` is what the import would book beside the feed's own transactions.

### Importing in stages

You can import a few accounts first and the rest later, from the same file.
A transfer whose other account is left out lands as a one-leg row on the side
that is imported. When a later run maps the other account too, that transfer
is **completed**: Purser books it as the first run would have with both
accounts mapped, and the earlier one-leg row becomes its leg (it is absorbed
into the transfer, so unlinking the transfer brings it back). Nothing is
counted twice and the same request again creates nothing. The preview counts
it per account: `completed_transfers` on the side that held the one-leg row,
`transfers` on the side that receives its leg now.

A one-leg row is completed only while it is still a plain posted row. One
that is `expected` (Quicken marked it uncleared), that the matcher holds, or
that sits on a closed account is left as it is, and the other side is then
not booked: the preview counts that leg `transfers_left_one_leg` on the
account that misses it. Post or void the row, then run the import again. A
one-leg row the auto-link pass has since joined with the bank's own transaction is
already a transfer; nothing more is booked for it.

The same goes for investment accounts: the transfers into one left out of
the register import are completed by a later run that maps it.

### Old rows that never cleared

A row Quicken marks uncleared imports as `expected`: the bank has not seen
it, so it waits in the forecast. That is right for last week's check. A file
that goes back years usually also holds old rows that never cleared (a
duplicate nobody removed, an account nobody reconciled), and each becomes a
forecast item and keeps its account from being closed. Decide what happens
to them in the request:

```json
{
  "uncleared_older_than": {"before": "2026-01-01", "action": "post"},
  "account_options": {
    "Example Old Loan": {"uncleared": {"before": "cutoff", "action": "post"}},
    "Example Bank Checking": {"uncleared": {"action": "expected"}}
  }
}
```

- `post`: uncleared rows dated before the threshold land posted. Purser's
  balance then matches what Quicken shows, which counts them.
- `leave_out`: they are not imported. Purser's balance then differs from
  Quicken's by exactly those rows; the report shows the amount as
  `skipped_uncleared` and `left_out.old_uncleared`.
- `expected`: no rule. An account's own entry uses it to keep the
  request-wide rule off that account.

The threshold is one of `before`, a date (the request stays the same request
whenever you run it), `before: "cutoff"`, the account's own cutoff (every row
of an account that has none), or `days`, a number of days before today.
`uncleared_older_than` applies to every account; an account's `uncleared` in
`account_options` replaces it for that account. So the uncleared rows of a
checking account its bank has not shown yet can wait while a loan nobody
reconciled posts everything before its cutoff.

Without a rule nothing changes: every uncleared row lands `expected`. The
preview counts the rows the rules touch per account (`old_uncleared_posted`,
`skipped_old_uncleared`). A transfer is decided as one: when neither side
cleared, it is posted when either side's account rule posts it, and left out
only when both sides' rules leave it out. With `post`, a later run also posts
the old rows an earlier import left `expected`.

## 4. Read the reconciliation report

Preview and commit both return `reconciliation`: one entry per mapped
account, with the file's running balance at each year end and at the last
imported row (`kind` `year_end`, `last_row`). An account with a cutoff has one
more date, the day before the cutoff (`day_before_cutoff`): the last day on
which Purser holds the file's rows and nothing the feed owns, so the latest
date on which the two can be compared row for row. An account that
[starts from the bank's balance](../starting-balance/) has one more, the day
before the feed's first row (`day_before_feed`, below). After the commit each
date also carries Purser's balance and the difference.

| Field | Meaning |
| --- | --- |
| `file_balance` | what Quicken's register shows on that date |
| `ledger_balance` | Purser's balance on that date |
| `difference` | ledger minus file; `0.0000` is a match |
| `uncleared` | rows Quicken marks uncleared: imported as `expected`, they wait outside the balance until they clear or you post them (on an account with no bank feed, ticking one when you [reconcile](../reconcile-an-account/#an-account-with-no-bank-feed) posts it) |
| `transfer_timing` | transfers Purser has booked by that date whose row in this register is dated later |
| `skipped_uncleared` | old uncleared rows you chose to leave out (step 3), up to that date |
| `starting_balance` | the account's [starting balance from the bank](../starting-balance/), when it is dated on or before that date |
| `unexplained` | the difference those four do not account for |

`status` is `matches`, `explained` (every difference is uncleared rows,
transfer dates, rows you left out or the starting balance) or `differs`. `left_out` counts the
register's rows that are not booked at all, with their total: zero-amount
rows, reminders, rows at or after the cutoff, and old uncleared rows left
out.

A difference is reported, never hidden: the import posts no adjustment. An
`unexplained` amount usually means the Purser account already held rows the
file does not (an earlier import, a feed) or a cutoff leaves part of the
history to a feed that has not delivered it.

**Transfer dates.** Quicken keeps each side of a transfer on its own bank's
date, often a few days apart. Purser books one transfer, on the earlier date.
A transfer that straddles a year end therefore shows in one account's year-end
balance a few days before Quicken shows it; `transfer_timing` is that amount.
It also covers a row the import landed one-sided that the auto-link pass then
joined with the other account's row: the transfer it makes is booked on the
earlier of the two rows' dates (see [Transfers](../transfers/)).

**A feed account's starting balance.** An account that starts from the bank's
balance holds one entry standing for everything before its first bank transaction.
The import's older history takes its place, and the entry shrinks to what the
file's rows from the cutoff up to the feed's first row hold: those rows are
not imported (the cutoff hands them to the feed), but the bank's balance
includes them. The report names the entry on each date (`starting_balance`).
Whether it is right shows on the day before the feed's first row
(`day_before_feed`): there Purser's balance is the bank's, and the file's
balance counts every row up to that day, the cutoff's included. A difference
on that date is one between Quicken and the bank, and makes the account
`differs`.

Rows Purser absorbs or links after the import never take money the file
holds: a row the import created is never absorbed into a transfer the same
import created, because both are rows of the file and its balance counts
both.

## 5. Commit

Run the same request against `POST /import/quicken`, or copy the edited
request back and add `--apply`:

```bash
docker compose cp quicken-request.json purser:/tmp/quicken-request.json
docker compose exec purser purser import-quicken /tmp/quicken-data \
  --request /tmp/quicken-request.json --apply
```

If the container (with Helm, the pod) was replaced since step 2, its `/tmp`
is empty: copy the data file in again first. With the Helm chart, copy the
request back and apply:

```bash
kubectl exec -i deploy/purser-api -- sh -c 'cat > /tmp/quicken-request.json' < quicken-request.json
kubectl exec deploy/purser-api -- purser import-quicken /tmp/quicken-data \
  --request /tmp/quicken-request.json --apply
```

Tens of thousands of rows take minutes: every row is written through the
audited ledger. The same request again creates nothing, its `create` entries
included: each finds the account its first run created.

If you copied the file into the container, remove the copy when you are
done. It is the whole Quicken file, unencrypted, and it stays in the
container until you delete it or the container is recreated:

```bash
docker compose exec purser rm -f /tmp/quicken-data /tmp/quicken-request.json
```

With the Helm chart, in the same pod:

```bash
kubectl exec deploy/purser-api -- rm -f /tmp/quicken-data /tmp/quicken-request.json
```

Purser archives what it read from the file (accounts, rows and lines, as
JSON) before it writes anything. It does not keep the data file, which also
holds bank logins and account numbers that the import never reads.

## 6. Close old accounts

With `close_closed: true`, after the rows are in, each Purser account whose
Quicken account is closed is closed too, on Quicken's closing date (or the
date of its last transaction, when that is later). An account is closed only
when nothing is left on it. One with a balance, with rows still `expected`,
or that several Quicken accounts were mapped into, stays open and is listed
in `left_open` with the reason. Clear up
what remains (post or void the expected rows, pay off or write off the
balance), then close it from its register page or with
`POST /accounts/{id}/close`, whose `as_of` closes it on Quicken's closing
date (`{"as_of": "2020-06-30"}`). Running the whole request again does the
same for every account that is now empty.

In a request with an `investments` block, the investment accounts it maps are
closed by the investment half, once both halves have written their rows (see
[Closed investment accounts](#closed-investment-accounts)); the register
half's `closed` and `left_open` list only the other accounts.

## What is and is not imported

- **Imported:** every register row of a bank, card, cash, loan or asset
  account, with its date (the register's date; the bank's posting date is
  used only for a row that has no register date), amount, payee, memo, category, [tags](#tags), split lines, cleared state and
  transfer links; opening balances, as opening balances: against the system
  account `equity.opening_balances`, the one a starting balance from the
  bank uses, so they are neither income nor spending.
- **Counted, not imported here:** reminders (`skipped_scheduled`), zero-amount
  rows (`skipped_zero_amount`), and investment activity
  (`skipped_investment`), which the
  [investment half](#investment-accounts) imports.
  Rows Quicken has deleted are counted in `file.deleted_rows`.
- **Left behind:** check numbers (Purser has no field for them), the bank's
  original payee text, attachments, budgets, bank connection settings,
  and, for investment accounts, tags, trades as trades, tax lots and realized
  gains.
- **Transfers that link nothing.** A row that names another account but has
  no matching row there (`file.unlinked_transfers`), or is only categorized
  Transfer (`file.transfer_categories`), imports as an ordinary row in its own
  register with that category. Quicken's balance for the other account does
  not include it, so Purser's does not either, unless you send it to an
  account (see [Transfers Quicken did not link](#transfers-quicken-did-not-link)).

### Tags

Your Quicken tags arrive as
[tags](../../how-to/search-transactions/#tag-your-transactions), on the
transaction or on the split line that has them, with their descriptions. Hidden
tags come too. Colors do not: Purser picks its own. A tag you already have in
Purser is used, whatever its capitals, and a tag that no imported transaction has
is not created. The preview lists the tags and how many transactions each goes on.

**This has not been tried on a real Quicken file with tagged transactions.** It
was built and tested with a made-up file. After the preview, compare a few tags
and their counts with Quicken before you commit. When Purser cannot tell which
transactions the tags are on, it imports everything else and says so with the
`tags_not_found` warning.

Transactions from an earlier import do not get their tags from a new one.

## Investment accounts

The steps above bring the registers. Investment accounts (brokerage,
retirement, deferred compensation) have a second half, from the same data
file: what each account held on every day, what it was worth, and its cash.
Holdings become [holdings entered in Purser](../manual-holdings/); cash
becomes ordinary transactions.

It is part of the same request. Map each investment account in
`account_map` like any other account (create it as a `brokerage` account, or
name one Purser has) and add an `investments` block:

```json
{
  "account_map": {
    "Example Bank Checking": "assets.checking",
    "Example Brokerage": {"create": {"type": "brokerage"}},
    "Example Old Plan": {"create": {"type": "brokerage", "path": "assets.old_plan"}}
  },
  "category_map": {"Investment Fees": "expenses.investing.fees"},
  "account_options": {"Example Brokerage": {"cutoff": "2026-01-01"}},
  "investments": {
    "security_map": {"EXAMPLE PLAN FUND": "EXPLAN"},
    "account_options": {"Example Brokerage": {"cutoff": "2026-01-15"}},
    "price_dates": "all"
  },
  "close_closed": true
}
```

One preview and one commit then cover the whole file, in one transaction:
the register half writes both sides of every transfer between a register and
an investment account, the investment half writes everything else of those
accounts, and together they give exactly the file's cash. The answer carries
the investment half under `investments`, with its own reconciliation of every
investment account and of the file's net worth. Do it in one request: an
investment account left out of the register half gets its transfers as
one-sided rows on the register side.

- `category_map`, `category_overrides` and each account's `cutoff` are the
  request's own: the cutoff is where the investment account's cash stops, and
  an override decides an investment account's cash rows as it decides a
  register row (see [Overrides and investment cash](#overrides-and-investment-cash));
- `investments.security_map`, `investments.account_options` (a holdings
  `cutoff`, and a `cash_cutoff` other than the request's),
  `investments.price_dates`, `investments.replace_closes` and
  `investments.skip_providers` are described below;
- `close_closed` closes an emptied investment account too, after both halves
  have written, once its cash is zero.

The investment half's preview counts what the register half adds to each
investment account in the same commit (`cash.register_planned`), so its
handover and its `closing` are what the commit does.

`purser import-quicken --write-request` writes such a request: every
investment account with history set to be created as a brokerage account (or
mapped to the one at its suggested path) and every security without a usable
ticker listed with an empty symbol to fill in. The preview's
`suggested_request` is the same request, without the empty symbols: the
preview's `needs_symbol` lists those. See the
[CLI reference](../../reference/cli/#purser-import-quicken).

The investment half also has routes of its own,
`POST /import/quicken/investments/preview` and
`POST /import/quicken/investments`, for running it again later (after
correcting a symbol, say) without the registers. Their request is the block
above on its own: `account_map`, `security_map`, `category_map`,
`category_overrides`, `account_options`, `price_dates`, `replace_closes`,
`skip_providers`, `close_closed`.

### What comes across

| From the file | In Purser |
| --- | --- |
| The shares an account held of a security, on every day the count changed | The position's share count on that day |
| A stock split entered in Quicken | A split on the position |
| Shares Added or Shares Removed (shares that came or went with no cash) | Shares added from outside (a buy funded from outside, with no price) or shares transferred out, before that day's count, so [investment performance](../../explanation/performance/) counts them as money added or taken out. On the day of a stock split they are counted in shares after the split |
| The file's closing prices for the securities held | Prices you recorded, on those dates |
| The cash side of a day's buys and sells | One transaction that day, "Securities trades", outside spending and income |
| A dividend or interest payment | An income transaction, one per Quicken row |
| A reinvested dividend | Income, and the same amount in that day's "Securities trades" |
| A fee or any other cash row | A transaction under the Quicken category |
| Money moved between two investment accounts | A transfer |
| The account's opening balance | An opening balance against `equity.opening_balances`, as the registers' are: neither income nor spending |
| An account Quicken marks closed | An account closed on that date (or on its last row or share change, when that is later), with `close_closed` |

No trade is recorded as a trade, and no tax lot or realized gain: Purser
records what you hold, not how you came to hold it. Cost basis and lots come
from your broker's own list (see
[Tax lots and stock awards](../lots-and-awards/)).

### Cash: the two halves together

An account's balance is its cash plus its holdings, so the cash has to be the
file's or the same money counts twice: once as the contribution you paid in,
once as the shares it bought.

This import records every cash movement **inside** the investment accounts.
The one thing it leaves alone is money moved between an investment account
and a bank, card or loan account (a contribution from checking, proceeds sent
back): that transfer belongs to the import of those registers, which writes
both of its sides. Each import writes its own part and never the other's, so
running both gives exactly the file's cash, in either order and however often.

Until the register import has run with the investment account mapped, the
account's cash here is short by those transfers. The report says so: for each
account and year end it lists the file's cash beside Purser's,
`file_register_transfers` is the part the register import brings, and
`cash_reproduced` turns `true` once the two agree on every day.

The "Securities trades" transactions are booked against a system account,
`equity.securities`, not a category: they never appear as spending or income
in a report or a budget. Dividends and interest do appear as income.

### Preview the investment accounts

```bash
curl -sS -H "Authorization: Bearer $PURSER_TOKEN" \
  -F file=@Example.quicken/data \
  -F 'request={"account_map": {}}' \
  https://purser.example.com/import/quicken/investments/preview
```

`POST /import/quicken/investments/preview` takes
`multipart/form-data`: the data file in `file`, the options as JSON text in
`request`. It writes nothing in the ledger. Like the register half it needs
read and write scope (read: it answers with what Purser holds; write: an
upload spends the server's disk) and takes a file up to
[`PURSER_QUICKEN_MAX_FILE_BYTES`](../../reference/configuration/). On the
machine where Purser runs, `purser import-quicken` reads the file from disk
instead. With an empty map the preview lists what the file has:

- every investment account: its Quicken type, whether and when it was
  closed, how many securities it held, and a suggested account path;
- every security held: its ticker, the `symbol` its position would be
  recorded under, and how many prices the file has for it;
- a count of positions whose share count Purser could check against
  Quicken's own lot records (`positions_checked`), and of those that do not
  add up (`positions_unverified`), which are left out;
- `downloaded_splits`: see [Splits Quicken downloaded](#splits-quicken-downloaded).

### Map investment accounts, securities and categories

```json
{
  "account_map": {
    "Example Brokerage": "assets.brokerage",
    "Example Brokerage (old login)": "assets.brokerage",
    "Example Old Plan": {"create": {"path": "assets.old_plan"}},
    "Example IRA": null
  },
  "security_map": {"EXAMPLE PLAN FUND": "EXPLAN"},
  "category_map": {"Investment Fees": "expenses.investing.fees"},
  "account_options": {"Example Brokerage": {"cutoff": "2026-01-15"}},
  "price_dates": "all",
  "close_closed": true
}
```

- a path or id maps a Quicken account to a brokerage account Purser has;
  `{"create": {}}` creates one whose holdings are entered in Purser, with the
  Quicken name unless you give another; `null`, or leaving the account out,
  skips it. Two Quicken accounts may map to the same Purser account (one real
  account kept as two in Quicken): their holdings and cash add up, and money
  moved between the two moves nothing;
- `security_map` gives a security the ticker symbol its position is recorded
  under. It is required for a security without a usable ticker (the preview
  marks it `needs_symbol`), such as a plan's own fund: choose any symbol you
  will recognize. Two Quicken securities with the same symbol become one
  position;
- `category_map` sends a Quicken category to a category path. The preview's
  `categories` lists every category the mapped accounts' cash rows use, the
  path each resolves to and whether it exists yet. Unmapped, Quicken's
  dividend and interest categories go to `income.dividends` and
  `income.interest`, and any other to its own name under `income` or
  `expenses`, created at commit;
- `price_dates` is `all` (every price the file has for a day an account held
  the security) or `month_end` (each month's last price, plus the price in
  effect on every day a share count changed);
- `replace_closes: true` replaces a price you already recorded for the same
  symbol and day when the file's differs. Without it your price stays, and
  the preview counts it under the security's `closes.to_keep`;
- `skip_providers` lists symbols whose prices you enter by hand (a token, a
  plan's own fund, a private holding): Purser never asks a price provider for
  them, so a listed security that happens to use the same ticker never
  prices your holding. The preview marks each such security
  `skip_providers`; see [Prices](#prices);
- `close_closed` closes each mapped account that Quicken marks closed, on
  Quicken's closing date (or the date of its last row or share change, when
  that is later), when it has no cash left in Purser.

### Overrides and investment cash

`category_overrides` reach an investment account's cash rows too: a fee, a
deposit, an employer contribution, any row Quicken gives a payee. A category
target books the row there. The preview and the result list, per override
that decided such a row (`category_overrides`, by its position in the
request), the rows and their total; one that matches only investment rows is
not reported as matching nothing.

An `[Account]` target on an investment row says the row is the other side of
a transfer. When Quicken never linked the two sides, send each to the other
account: the register line to `[Example Brokerage]`, the brokerage row to
`[Example Bank Checking]`. The register half then writes the transfer, both
sides, and the investment row of the same amount dated up to `within_days`
away (5 by default; nearest date first, each row once) is that transfer
(`paired`, with `most_days_apart`), not a second deposit; the transfer keeps
the register line's date. An investment row sent to an account with no such
register line keeps its own category (`unpaired`, with `unpaired_dates`).
Amount and date conditions decide investment rows too, and
`left_out_by_amount` and `left_out_by_dates` count them there.

Send the request to the preview again. Each mapped account now carries a
`plan` with exactly what the commit will do: `quantities_to_record`,
`splits_to_record`, `already_recorded`, a `cash` block, and anything that
needs your attention:

| In the plan | Meaning |
| --- | --- |
| `refusal` | The commit would refuse the whole request over this account, for the reason given. |
| `needs_symbol` | Securities to add to `security_map`. |
| `conflicts` | Securities left out: Quicken's lots do not add up to its transactions (`unverified`), or the Purser position cannot take the history (`position`). |
| `negative_days` | Days Quicken shows a share count below zero (shares removed before the entry that added them). Purser records zero for those days. |
| `splits_folded` | Splits recorded as a new share count rather than as a split, because the ratio or the day could not be recorded as one. |
| `cash.rows_to_record` | Transactions the commit will create: `securities_days`, `income_rows`, `other_rows`, `transfers`. |
| `cash.register_transfers` | Transfers with bank, card and loan accounts, left to the register import; their sum is `register_transfers_total`. |
| `cash.changed_days` | Days whose "Securities trades" transaction is already recorded with another amount, because the file's trades for that day changed since. It is left as it is: correct that transaction yourself. |
| `cash.handover` | See [Accounts that have a feed](#investment-accounts-that-have-a-feed). |
| `cash.register_planned` | In one request: the rows the register half adds to this account in the same commit (rows and total). |
| `cash.carries` | The account holds cash rows of its own after the file's cash ends and gets no handover: the file's cash on `as_of` carries into every later balance. |
| `later_counts` | Share counts Purser holds for a day after the file's last count that differ from it: the position reads the file's count until then and Purser's from that day. A buy or sale recorded first continues from the file's count and is not listed. The count where a `cutoff` joins the two is in `cutoff_notes` instead. |
| `cutoff_notes` | On an account with a `cutoff`: where the file's counts meet Purser's. `no_later_count`: the file still holds the security on the cutoff day and Purser has no count of its symbol from then on. `count_differs`: the file's count on the day before the cutoff is not Purser's first count from it. See [Where the cutoff joins two records](#where-the-cutoff-joins-two-records). |
| `cutoff_check` | For an account with a feed: the numbers behind the cash cutoff, as for a register. |
| `closing` | What `close_closed` does with an account Quicken marks closed: `closes` on `closed_on`, or stays open for `reason` (`cutoff`, `balance`, `uncleared_rows`, `refused`). |

### Investment accounts that have a feed

An account's holdings come from one source on any day: the feed, or positions
entered in Purser. The file owns the past and the feed owns the present.

- **Holdings entered in Purser** (`holdings_source` `manual`): the whole
  history is recorded. Counts you recorded yourself for later days stay.
- **Holdings from the feed**: the import records only the days before the
  feed's first holdings, and only when you say so. Set the account's `cutoff`
  to the `default_cutoff` the preview reports (the date of the feed's first
  holdings) or earlier; without it the request is refused. From that date on
  the account shows what the feed reports, untouched.
- **Set to feed holdings but never fed** (a new account's default): the
  commit switches it to holdings entered in Purser.

Cash has a cutoff of its own, `cash_cutoff`, which is the `cutoff` unless you
give another: cash rows dated on or after it are left to the feed. The
preview suggests one (`default_cash_cutoff`): the date of the first row
Purser holds on the account from any source but a file import, the date the
register half suggests too. `cutoff_check` gives the numbers, as for a
register, and per candidate the rows Purser already holds before it
(`held`).

Where the feed keeps the account's balance in step with the broker's (the
default for an account whose holdings come from the feed), its days were
already made right against the rows Purser held. So that the file's cash does
not carry into them, the commit records one "Cash before the feed"
transaction on the cash cutoff, outside spending and income, that takes it
back out: what file imports (both halves, this run and earlier ones) booked
before the cutoff. A row you entered by hand, the feed's own transactions and a
starting balance stay as they are, so from the cutoff on the account's cash
is exactly what it was before the import. The plan shows the amount as
`cash.handover`; in one request it counts the register half's transfers. Run
the import again after a separate register import has brought its
transfers, and the handover follows.

A transaction from the file counts once, at the file's amount, also after you
corrected or voided it, linked it as a transfer with its other side, or
unlinked it again: the next run of the same request adds no "Cash before the
feed" row for it. Your change itself does move the account's cash, from the
cutoff on: raise a deposit from 100.00 to 120.00 and the cash is 20.00 higher,
void it and it is 100.00 lower.

One case does add a row: the account already had the money before the import,
as a manual transaction or because you had made the checking transaction a
transfer to it. Once the file's transaction is linked into the same transfer,
that second record of the money is gone, and the next run gives back what was
taken out for it. If the account synced between the link and that run, the
sync has already made up for the money, so the run puts the cash off by
that amount until the next sync.

If you correct or void the "Cash before the feed" row yourself, the next run
of the same request records the difference again. The preview shows that
amount as `cash.handover` before anything is written, so you can decide: if
your correction is the figure you want, do not commit that request again.

An account whose holdings are entered in Purser gets no handover. When it
already holds cash rows of its own after the file's cash ends, the plan says
so (`cash.carries`): the file's cash carries into every later balance, and
you decide whether to stop it with a `cash_cutoff` or correct it by hand.
Likewise `later_counts` lists the share counts you recorded for a later day
that differ from the file's last one.

### Where the cutoff joins two records

With a `cutoff`, the file gives the days before it and Purser already holds
the days from it on: the feed's holdings, or counts recorded in Purser. The
plan compares the two at the join, per security, in `cutoff_notes` (the
reconciliation repeats them, in the preview and after the commit):

- `no_later_count`: the file still holds shares on the cutoff day and Purser
  has no count of that symbol from then on. On an account whose holdings
  are entered in Purser, the file's count then carries into every later
  day. Often it is the same fund under another name: the file knows it by
  its ticker (`EXFND`, say) and Purser by a plan's fund number
  (`FUND0412`). Map the security to Purser's symbol in `security_map` and
  preview again; if the position really ended, record a count of 0 for it on
  the cutoff date, and the note clears. On a feed account the feed's holdings
  replace it from the feed's first holdings, so the mapping is what matters:
  the note lists the feed's symbols that no security of the file takes
  (leaving out lines with no share count, such as cash, and holdings the
  feed could not name). A fund the feed names by a description rather than
  a ticker cannot be a `security_map` target, and the note says so.
- `count_differs`: the file's count on the day before the cutoff is not
  Purser's first count from it (`file_quantity` against `purser_quantity`
  on `purser_on`), so the value steps by the difference there. When Purser's
  first entry after the cutoff is a buy or a sale, it continues from the
  file's count and there is no note; a bank transaction with no share count is not
  compared. Counts are
  compared exactly: shares reinvested on the cutoff day show as a
  difference, which they are. An "Add Shares" entry standing in for
  purchases the file never recorded is a common cause.

These are notes: the commit records the same with or without them.

Choosing where an account's holdings come from is an admin's decision
everywhere in Purser. A commit that switches an account, or creates one
(created with holdings entered in Purser), therefore needs a token with the
admin scope; the preview says so with `requires_admin`.

### Commit the investment accounts

```bash
curl -sS -H "Authorization: Bearer $PURSER_TOKEN" \
  -F file=@Example.quicken/data \
  -F request=@request.json \
  https://purser.example.com/import/quicken/investments
```

`POST /import/quicken/investments` (read and write scope) records the plan and answers
with what it recorded and the reconciliation report after the import. Net
worth for every past day is brought up to date in the background.

Running the same request again is safe: positions, prices and transactions
already recorded as the file has them are left alone, so a second run records
nothing, except a difference in the cash of an
[account that has a feed](#investment-accounts-that-have-a-feed) that its
preview shows as `cash.handover`. Send the first request's own cutoffs, not
those of a later preview or its `suggested_request`: an earlier cutoff takes
the file's cash out twice. Map an account the first run created by its path
the second time.

Purser 2026.12.9 and earlier could add a "Cash before the feed" row on a
second run after one of the file's transactions had been linked as a transfer.
Running the same request again takes it back out; the preview shows the amount
as `cash.handover`. Look at two things first:

- **Has the account synced since the row was added?** Where the feed keeps the
  balance in step, that sync has already made up for the row, and today's
  balance is right. Running the request again corrects the days from the cutoff
  to that sync, but moves the balance from that sync on by the same amount. The
  next sync makes today's balance right again; the days between the two syncs
  stay off.
- **Did you offset the row with a transaction of your own?** The run takes the
  row out as well, so remove your own transaction or do not run the request.

Purser 2026.12.9 and earlier could record too few shares added or removed on
the day of a stock split, which performance showed as a gain or loss, or leave
the position out. Run the import again to correct it. A closed account is
reported, not changed: reopen it first.

### Prices

The file's prices are stored as prices you recorded. For a symbol your
[Market data](../manual-holdings/) provider knows, the provider fills the
days the file has no price for; on a day both have one, the file's is used.
A security no provider knows keeps the file's prices and, from then on,
whatever you record for it.

A provider knows a security by its ticker only. When the file's ticker for a
holding priced by hand (a token, a plan's own fund) is also a listed
security's, the next price fetch stores that security's prices and values
your holding from them. Before the import, put the symbol in the request's
`skip_providers` so no provider is ever asked for it. After the fact, turn
on "Don't fetch prices for this symbol" for it in Settings, Market data, and
tick "Also remove the prices already fetched for it" (or call
`DELETE /prices/symbols/{symbol}/provider-closes`): the prices you recorded
stay, and the holding is valued from them again.

A price you recorded by hand for a day the file also has a price for is kept
unless the request sets `replace_closes`; the result counts kept prices in
`closes_kept` and replaced ones in `closes_replaced`.

Prices in a Quicken file are as traded. When a split was entered in Quicken,
Purser records it as a split, so an older price is read in the shares of its
day and the position's value does not jump on the split date.

On an account whose holdings come from the feed, the history before the feed
is valued like a holding you entered in Purser: a price stored later for one
of those days (one you record, a later import's, or one the daily price job
fetches) values it again from that day, and net worth follows. The days from
the feed's first holdings on stay the feed's.

A feed that sends a fund with no value (a plan's own fund no provider prices)
is valued from the stored price in effect, so the file's prices can give such
a holding a value today, in any feed account. The preview and the result list
each one under `revalued_holdings`: the account, the symbol, its value before
and after, and the change.

### Splits Quicken downloaded

Quicken downloads stock splits along with prices but applies none of them: a
position's shares change only when a split is entered in the register. The
preview's `downloaded_splits` lists every downloaded split dated while an
account held the security for which the file has **no** split entered, with
the ratio (new shares to old) and the shares held the day before.

Such a split is either one you handled another way in Quicken (shares added
by hand) or one that was missed, in which case the file's share counts after
that date are too low or too high. Nothing is changed for you. Check the
position's count against a statement; if a split is missing, enter it in
Quicken and import again, or record it in Purser afterwards.

### Read the investment reconciliation

Both the preview and the commit return `reconciliation`:

- `accounts`: for each mapped Purser account, at every year end and today,
  the file's securities value (`file_value`) against Purser's
  (`purser_value`), the file's cash against Purser's, and the two totals. Two
  Quicken accounts mapped to one account are compared as their sum.
  `in_history` is `false` for a day on or after the account's cutoff, where
  Purser's holdings are the feed's; `in_cash_history` the same for its cash
  cutoff.
- `net_worth`: at the same dates, the file's net worth (every account's cash
  and every investment account's securities) against Purser's. Accounts the
  request leaves out (mapped to `null`, or investment accounts it does not
  name, listed in `left_out_file_accounts`) are part of the file's figure:
  `file_left_out` is what they held in the file that day, and
  `file_net_worth_without_left_out` and `difference_without_left_out` give
  the comparison without them.

After a commit `value_difference` should be `0.00` for every day in the
account's history. A difference means a security was left out (see
`conflicts`), a day Quicken shows a negative count, or a security the file
has no price for yet (`unpriced_in_file`). `cash_difference` should be
`0.00` once the register import has run; before that it equals
`file_register_transfers`. A line of another account that a category
override sends to this one (`[Brokerage One]`) and that this account's own
register never recorded is booked on both sides, so it adds cash the file's
account does not hold: `booked_by_overrides` is their running total, and
`cash_unexplained` (`cash_difference` less it) is what is left to explain.
`cash_reproduced` counts those lines. On a day after the cash cutoff of an
account whose feed keeps its cash true, the handover took that cash out with
the file's other rows, so `booked_by_overrides` is `0.00` there and
`cash_unexplained` is the `cash_difference` between the file and the feed.

### Closed investment accounts

An account closed in Quicken is created like any other, given its history and
closed on Quicken's closing date, or on the date of its last row or share
change when that is later. It counts in net worth for the years it
existed and for nothing afterwards. An account that was sold out and emptied
ends at zero cash and zero holdings once both halves have run, and is then
closed: in one request with `close_closed`, in that run, after both halves
have written. The preview's `closing` says so beforehand. While cash is left
on it (the investment half run alone, before the register import has brought
the money moved out) the result lists it under `left_open` with the reason
(`balance`, with the amount), and nothing is posted to force it shut. Run
this import again afterwards and it closes.

## If you imported a CSV export first

A row from the data file has the same identity as that row in Quicken's CSV
export, so importing the data file over a CSV import adds nothing for rows
both hold. This depends on how the CSV was imported:

- It needs the CSV's `Account` column: rows imported from a single-account
  CSV with no such column were filed under a generic name and do not match.
- Two Quicken accounts with the same name: the data file shows the second as
  `Name (number)`, while a CSV has both under `Name`. Rows of the second do
  not match what the CSV import filed.
- The date, amount, payee and memo must be the ones the register shows. A
  CSV imported with a column mapping that left the memo out does not match
  rows that have a memo.
- A split row matches the CSV's single row for it, and its lines are then
  not imported: the row keeps the one category the CSV import gave it. To get
  the lines, remove that import first (`purser admin purge-retired-rows`, see
  the [CLI reference](../../reference/cli/)) and import the data file.
- A split the CSV import holds **one row per line** (Quicken's CSV export
  writes a split that way) does not match: no single CSV row carries the
  split's total, so the data file's split row is new and committing it would
  count the split twice. Purser does not try to recognise the lines as the
  split, since nothing in them says they belong together. The preview does
  catch the overlap: `overlaps` lists, per account, each month in which the
  import adds rows to an account that already holds rows there and the month
  would then not match the file, with the rows added, the rows held and the
  difference; the `overlapping_import` warning gives the totals. Each entry's
  `cutoff` is the first row the account holds in those months: set it as the
  account's cutoff (the Import page's "Import only what is older than" does)
  to take only the file's older rows, or remove that import of those months
  first.
- A transfer whose two sides carry different dates was two transfers in the
  CSV import, one per date, because CSV names only the other account. The
  data file adds nothing on top of them, and does not join them; remove the
  CSV import first to get one transfer.

To replace that import with the data file instead, together with the
corrections, transfers and reconciliations made on top of it, follow
[Replace an earlier import](../../how-to/import-qif-csv/#replace-an-earlier-import).

Always preview first: `would_import` near zero and `skipped_dedup` near the
row count is what a matching earlier import looks like.
