---
title: CLI
description: "One image, multiple roles: purser serve, worker and migrate, plus keygen, seed-demo, reset-password, import-quicken and guarded admin commands."
---

The `purser` command is the single entrypoint for every role. `purser
--version` prints the version, the commit the build was made from and when
(`purser 2027.1.1 (commit 0123abc..., built 2026-11-30T12:00:00Z)`;
`unknown` for a build that was not stamped, such as a plain `docker build` or
a source checkout); `GET /healthz` reports the same of a running instance. All role
commands **fail fast without a valid `PURSER_ENCRYPTION_KEY`** (or
`PURSER_ENCRYPTION_KEY_FILE`), and a wrong-key canary check fails closed before
anything serves. A setting they cannot use stops them with one `error:` line
before they bind a port or touch the database: for example a
[secret file](../../reference/configuration/#secrets-in-files) that is missing, unreadable,
empty or not a regular file, or a secret set both as a variable and as a file.
`serve` and `worker` write their log lines to stdout; every other command
writes them to stderr, so its stdout holds only its answer (`--json` output
parses as one document).

## Role commands

### purser serve

Apply migrations, then serve the API, the MCP endpoint, the Purser UI, and
the in-process job scheduler. The default single-process deployment. With
`PURSER_INERT=true` it starts no scheduler, serves no HTTPS port and makes no
outbound call but the OIDC sign-in (see
[Test a restore without touching your bank](../../how-to/backup-restore/#test-a-restore-without-touching-your-bank)).

It serves the same API on two ports: `PURSER_PORT` (8000, plain HTTP, for
browsers and agents) and `PURSER_HTTPS_PORT` (8443, HTTPS, for the native
Purser apps; `0` turns it off). The first start creates Purser's own
certificate authority, which signs the HTTPS port's certificate. Nothing about
the HTTPS port stops the HTTP one: if it cannot be served (the port is taken,
the authority cannot be read), the log has an `https port not served` error
naming `PURSER_HTTPS_PORT` and the cause (for example `Address already in
use`), HTTP serves as usual, and "Connect a device" shows that reason instead
of a link. See
[HTTPS for the Purser apps](../../how-to/docker-compose/#https-for-the-purser-apps).

While no account exists, `serve` prints the one-time **setup code** the
first-run wizard asks for, as one JSON log line at every start (whatever
`PURSER_LOG_LEVEL` is):

```text
{"setup_code": "XXXX-XXXX-XXXX-XXXX", "event": "first-run setup code: enter it in the setup wizard to create the administrator", "level": "info", "timestamp": "2026-01-05T12:00:00Z"}
```

The code is the same at every start, and in every `serve` process sharing the
database, until the admin account is created; then it is deleted and the line
no longer appears. `worker` and `migrate` do not print it. See
[First-run setup and the setup code](../../explanation/security/#first-run-setup-and-the-setup-code).

### purser worker

Run only the scheduled jobs (sync, matching, forecasting, the budget check,
webhook and event delivery, retention). For
the optional role split: run `serve` with `PURSER_DISABLE_SCHEDULER=true`
alongside one `worker` — same image, same configuration. With
`PURSER_INERT=true` the worker runs no job and stays up idle.

### purser migrate

Apply database migrations to head and exit. `serve` and `worker` migrate on
startup, so this exists for init containers and manual control.

Every role holds a Postgres advisory lock while it upgrades, so processes that
start together (a `serve` + `worker` split) take turns instead of racing: the
later one waits, logs that it is waiting, then finds the schema already at
head.

## Utilities

### purser keygen

Print a fresh Fernet key for `PURSER_ENCRYPTION_KEY` (or its key file).

### purser seed-demo

Seed a small realistic demo dataset: a few accounts, two complete months of
synthetic transactions and the current month up to today, a transfer pair a
month, one recurring bill, one card-payment transfer schedule and an active
demo budget — enough to exercise matching, forecasting, budgets and every
read tool without a bank connection. The current month holds the same rows
as the earlier two, as far as today's date, so what it shows depends on the
day you seed: the rent, for instance, is a scheduled bill still to come
until the 19th and a posted transaction from then on. Every month spends the
same on each category, but the restaurants, the coffee shop and one grocery
store fall on different days from month to month, as they would in real
life. The paychecks, the utility bill and the savings transfer repeat on the
same days, so once each has happened three times the daily schedule
detection suggests a scheduled transaction for it; the suggestions wait on
the **Needs attention** page, under Recommended scheduled transactions, for
you to accept or reject.

Skips silently when the database already holds user data — any real account
or any transaction. What the migrations seed (the category tree and the
system account `equity.securities`) does not count. `--force` seeds anyway
and writes a `seed.force` audit row.

### purser reset-password

```bash
docker compose exec purser purser reset-password you@example.com
docker compose exec purser purser reset-password you@example.com --enable
kubectl exec deploy/purser-api -- purser reset-password you@example.com   # Helm
```

Print a one-time reset code for the account with this email, for someone who
cannot sign in, a sole administrator included. The person enters the email,
the code and a new password at `PURSER_PUBLIC_URL/reset-password` (the sign-in
page's **Forgot your password?**). The command takes no password, so none
reaches shell history; it prints the code to its own output only, never to
Purser's log or the audit log, and Purser stores only a SHA-256 digest of it.

- The account's password and every sign-in of it end now, for good; only the
  code sets a new password. API tokens keep working.
- The code works once, for one hour. Running the command again replaces it.
  While a code from this command is outstanding, Purser's web app and API
  cannot replace it, whoever asks.
- Audited as `user.password_reset_issued` with `via: host`; redeeming it as
  `user.password_reset`.
- It refuses, and changes nothing, for an account that signs in only through
  SSO (it has no password). For an unknown email it lists the emails that have
  a password, and marks the disabled ones. Exit status 1 in both cases.
- It also refuses, and changes nothing, for a person an administrator
  [disabled](../../how-to/disable-a-user/) (exit status 1). `--enable` enables
  them first (audited as `user.enable` with `via: host`): the code then lets
  them in, and someone who signs in only through SSO is enabled without a code.
  Their old API tokens stay revoked. For a person who is not disabled the flag
  changes nothing.
- It does not show or change the encryption key. Like the other roles it needs
  the key and the database settings, and applies pending migrations first.

See [Forgot your password](../../how-to/forgot-password/).

### purser import-quicken

```bash
purser import-quicken <data-file>                                    # dry run, no mapping yet
purser import-quicken <data-file> --write-request request.json        # dry run + a starting request
purser import-quicken <data-file> --request request.json              # dry run of that request
purser import-quicken <data-file> --request request.json --apply      # import
```

Import a Quicken for Mac data file read from this machine's disk: the file
named `data` inside the `.quicken` bundle, or the bundle folder itself. It
runs the same import as `POST /import/quicken`, without sending the file
through a browser or a proxy. See
[Move from Quicken for Mac](../../how-to/move-from-quicken-mac/).

- **Dry run by default.** It prints what the reader found, each account with
  what would be imported, and the file's balance at each year end. Nothing is
  written.
- `--request FILE` is the REST request as JSON: `account_map` (each Quicken
  account to an existing account path, to `{"create": {...}}`, or to `null`),
  `category_map`, `category_overrides` (a `category` may be `[Quicken
  account]`, sending lines Quicken did not link to that account, or an entry
  may give `"balance_only": true` instead), `balance_only_categories` (the
  file categories whose lines go to the balance-adjustments category,
  `expenses.reconciliation_adjustments`, never spending or income, such as
  Quicken's `Adjustment`),
  `account_options` (`cutoff`, `invert`, `uncleared` for the account's own
  rule on old uncleared rows, `left_out_category` for an account left out),
  `uncleared_older_than` (`before` a date or `"cutoff"`, or `days`; and
  `post`, `leave_out` or `expected`), `close_closed`, and `investments`
  (`security_map`, `account_options`, `price_dates`, `replace_closes`,
  `skip_providers`): with it the same run
  also records what the investment accounts named in `account_map` held, the
  file's closes and their cash, in the same transaction, and prints their
  part after the registers: what the registers add to each investment
  account in the same run, the handover, the cash cutoff's numbers, what
  `close_closed` would do, counts and cash Purser already holds past the
  file's, feed holdings the file's prices give a value, prices you recorded
  by hand that stay, and the symbols priced by hand. With
  `close_closed`, the investment accounts are closed after both halves.
- `--write-request FILE` (dry run only) writes a starting request: every
  account with history mapped to the Purser account its suggested path or its
  name already finds (with the cutoff the preview suggests when a feed covers
  it), or set to be created at its suggested type and path
  (also when one of the two is closed and the other open: such a match is
  listed in the request's `review` notes and printed, for you to confirm);
  investment accounts as brokerage accounts with an `investments` block that
  lists each security without a usable ticker with an empty symbol to fill
  in; an account closed in Quicken whose uncleared rows would wait as
  expected given a rule that posts them; an account of a Quicken type Purser
  does not know left out (`null`) until you give it a type or map it;
  `close_closed` on; uncleared rows dated more than 90 days before today
  posted (`uncleared_older_than` with that date); and each category sent to
  the one existing category with the same name as its last part. It is the
  API preview's `suggested_request`, written as JSON. Edit it, then pass it
  with `--request`.
- The dry run also prints, for an account a feed covers, Quicken's and
  Purser's balance on the day before the first bank transaction and what each
  candidate cutoff leaves out, why an override matches nothing, and per
  override the lines its amount or dates leave out and, for an `[account]`
  target, the lines that paired with the other register's side and those
  booked alone, with their dates, and per account and year the lines
  `balance_only_categories` sends to the balance-adjustments category (and
  those an earlier import already booked under another category), and
  adjustments on two accounts that look like one transfer.
- `--apply` imports, then prints Purser's balance beside the file's on every
  date, the one-leg transfer rows it could not pair with the account the
  file names (with the `confirm_transfer` ids of the nearest opposite row),
  the accounts it closed and the ones it left open. It needs
  `--request`. The same request again creates nothing: a `create` entry finds
  the account its first run created.
- `--json` prints the whole preview or result as JSON instead of the summary.

The file is opened read-only and never changed, and nothing is created
beside it. Quit Quicken first and copy the whole `.quicken` item: a locked
file, one with a `data-journal` beside it, an encrypted (password-protected)
file, a file from a
Quicken version that stores its data differently and a file that is not a
Quicken data file each stop with one `error:` line saying what to do, and
exit status 1.

What the reader met that deserves a look (rows it could not read, dates at
an unusual time of day, account types it does not know, a `data-wal` beside
the file) is printed as `warning:` lines, in the dry run and after the
import.

An operator command: like the other roles it needs the database and the
encryption key, not a token, and applies pending migrations first. Its audit
rows (`quicken.import`, and `account.create` and `account.close` for the
accounts it creates and closes) carry no token.

## Guarded admin commands

Offline remediation. Back up first.

### purser admin move-opening-balances

```bash
purser admin move-opening-balances          # dry run: lists the rows
purser admin move-opening-balances --yes    # moves them
```

File imports book an account's opening balance against the system account
`equity.opening_balances`, neither income nor spending. Imports by earlier
versions of Purser booked it to the category `income.opening_balances`, where it counts
as income in the account's first year (a card's or a loan's as negative
income). This moves those rows: every posted row an import created with one
leg on a real account and one on `income.opening_balances` is corrected
through the ledger's reversal pair, dated its own date, onto
`equity.opening_balances`. No account balance changes, the income of that
year nets to zero, and importing the same file again still creates nothing.
Rows booked there by hand are left alone. A row on a closed account is
refused and listed, with exit status 1: reopen the account, run this again,
close it. Audited as `transaction.opening_balance_moved`, with no actor.

### purser admin delete-account

```bash
purser admin delete-account <path-or-uuid>        # dry-run pre-flight report
purser admin delete-account <path-or-uuid> --yes  # execute
```

Hard-delete a **duplicate** account and free its content hashes for
re-import. Dry-run by default; refuses virtual, SimpleFIN-attached, and
parent accounts. The append-only raw feed archive is never touched. This is
deliberately a CLI, not an API — no token scope can delete an account.

Bank transactions on your other accounts stay there: a split with a line to the
deleted account, or a transfer that matched two bank transactions, becomes an
ordinary transaction again. A transaction you changed into a transfer with the
account goes back to what it was before you changed it: its category, and its
payee and date if you edited them since. A memo stays. A transfer you entered as one,
with no bank transaction behind it, is deleted with the account.

Scheduled transactions that pay from the account or into it are deleted too,
with their planned payments; a planned payment on another account stays if you
set its amount or date yourself. A schedule that only has a split line to the
account stays, without that line's account: check it and choose another.

Rules that name the account are deleted in every state, archived ones too: a
transfer rule with the account on either side, and a rule that files
transactions to it. A rule that only looks at transactions on the account stays.
The dry run lists the schedules and the rules that will go.

### purser admin purge-feed-rows

```bash
purser admin purge-feed-rows <path-or-uuid>                      # dry-run report
purser admin purge-feed-rows <path-or-uuid> --since 2026-05-01   # bounded
purser admin purge-feed-rows <path-or-uuid> --yes                # execute
purser admin purge-feed-rows <path-or-uuid> --include-corrections --yes
purser admin purge-feed-rows <path-or-uuid> --keep-earlier-feeds --yes
```

Hard-delete an account's **feed-origin** rows (any status) so the archive
can re-derive them — the repair half-step for feed data that imported wrong,
such as a sign-inverted stream. QIF, manual, and agent rows are never
touched; linked transfers unlink first so the counterpart's bank line
survives; the raw feed archive stays whole. Dry-run by default. Follow with
`replay-archive`.

A replay re-imports only the bank account that feeds the account **now**, on
its connection. If the account's feed was replaced (an admin mapped another
bank account onto it) or removed, the rows the earlier bank account delivered
are still in the archive, but no replay brings them back. The dry run counts
these **earlier bank transactions** with the dates they span and a sample, and `--yes`
refuses while there are any, unless you choose:

- `--keep-earlier-feeds` keeps them and purges only the rows a replay
  rebuilds.
- `--include-earlier-feeds` deletes them too, knowing the replay will not
  re-land them.

`--since` after the earlier feed's last row also avoids them. An account that
never changed feeds has none, and purges as it always did.

A bank transaction that was **corrected** after import (recategorized by a person, an
agent or a rule, or re-booked as a securities trade's cash) is refused: its
correction would stay behind beside the row the replay re-lands, and the
account would count it twice. The dry run counts such rows and their
correction chains, and lists the ones a person or an agent corrected.
`--include-corrections` purges each corrected row together with its whole
correction chain; a correction a person made is then lost, so make it again
after the replay. A chain that converted the row to a transfer (a leg on
another account) is refused either way: convert it back to a category first.

A voided bank transaction (see
[Void a duplicate or information-only row](../../how-to/review-new-transactions/#void-a-duplicate-or-information-only-row))
is a correction too: it is refused without `--include-corrections`, and with
it the row and its correction chain are purged but the void is kept, by the
row's bank identity, and the replay voids the re-landed row again. The dry
run counts them as voided rows kept for the replay.

A bank transaction that a securities sale or purchase linked as its cash (see
[Enter holdings in Purser](../../how-to/manual-holdings/)) is refused even with
`--include-corrections`: the dry run counts such rows, and `--yes` exits
naming each trade and these steps:

1. Reopen the position if it is closed.
2. If the account's holdings come from the feed, switch it to manual.
3. Reverse the trade, which gives the row its category back.
4. Purge with `--include-corrections`.
5. Replay the archive.
6. Record the trade again, linking the re-imported row (`transaction_id`).

### purser admin replay-archive

```bash
purser admin replay-archive <connection-uuid>                    # plan only
purser admin replay-archive <connection-uuid> --since 2026-07-01 # bounded
purser admin replay-archive <connection-uuid> --yes              # execute
```

Re-import a connection's archived payloads, oldest first. Content-hash
idempotent: rows already in the ledger skip, purged rows re-land — with
`feed_invert` now set on an account, its rows re-land sign-corrected under
their original identities. A posted row that a fetch carried more than a week
back under a new description, beside an original the ledger holds, skips as
re-described, just as the sync skipped it (`skipped_redescribed` in the
summary). A copy the bank re-sent with the opposite sign of a posted row an
earlier fetch landed skips the same way (`sign_changed` and
`skipped_sign_changed`; see
[When a bank changes its sign convention](../../how-to/simplefin/#when-a-bank-changes-its-sign-convention)),
and a replay reports nobody again what the live sync already reported.
`feed_invert` applies to every fetch a replay re-imports, so a history whose
bank changed convention partway replays with one setting for all of it.
A re-landed row whose void a purge kept is voided again
(`voids_reapplied`). Commits per fetch, so an interrupted replay keeps its progress and
re-running is safe.

A replay re-derives transactions only. A loan's or a feed-mapped asset's
reported balance and a brokerage's holdings describe the moment each fetch was
made, and the live sync already recorded them, so a replay records no
"Balance the lender reported" or "Balance the bank reported" rows and no
holdings snapshots.

### purser admin rederive-feed-basis

```bash
purser admin rederive-feed-basis                          # every brokerage account, counts only
purser admin rederive-feed-basis assets.brokerage         # one account, counts only
purser admin rederive-feed-basis assets.brokerage --yes   # write
```

Re-derive the cost basis of an account's feed holdings snapshots from the
archived fetches, as a sync would store it today: the feed's total, shares
times purchase price when it sent no cost basis (unless the setting is
**not to be used**), a cost basis equal to the
purchase price times the shares, otherwise as the account's **Cost basis from
the feed is** setting (`feed_cost_basis`) reads it (see
[Cost basis from the feed](../../how-to/simplefin/#cost-basis-from-the-feed)).
Run it after changing that setting, so the holdings already synced read the
same way as the next sync. Only the basis changes; quantities and values stay
as recorded, and the archive is only read. A snapshot whose fetch no longer
names the account (its feed was replaced or removed) keeps its basis and is
counted. Prints, per account, the bank transactions and how many would change; nothing
is written without `--yes`, which writes in one transaction and records one
`account.rederive_feed_basis` audit row per account it changed. Re-running
changes nothing.

### purser admin purge-retired-rows

```bash
purser admin purge-retired-rows <path-or-uuid>                                 # list batches
purser admin purge-retired-rows --all-accounts                                 # list batches, every account
purser admin purge-retired-rows <path-or-uuid> --batch <created_at>            # dry-run report
purser admin purge-retired-rows --all-accounts --batch <created_at> \
    --include-corrections --unlink --apply                                      # retire a whole import
purser admin purge-retired-rows <path-or-uuid> --row <transaction-id>          # a manual transaction
```

Remove rows that **no feed can rebuild**, together with everything derived
from them: an earlier import you want to replace with better data, rows an
ingest path that no longer exists left behind, or rows typed by hand (an
old-form opening balance, a patch row). `purge-feed-rows` selects rows by
fetch and cannot reach them.

**Choosing what goes.**

- `--batch <created_at>` (repeatable) names an import's **creation batch**:
  every row one import commits shares that transaction's `created_at`
  timestamp. Without `--batch` or `--row`, the command lists the batches,
  oldest first, each with its row count by status, its date range, the audit
  actions recorded at the same instant (`qif.import`, `csv.import` or
  `quicken.import` marks a manual import, `transaction.opening_balance_moved`
  a `move-opening-balances` run; the audit trail is pruned after
  `audit_retention_days`, so an old batch may show none) and, with
  `--all-accounts`, the accounts it touches. Copy the timestamp exactly as
  listed.
- Name an account to take the batch's rows on that account only, or pass
  `--all-accounts` instead of an account to take them on every account. A
  multi-account file is one batch, so `--all-accounts` removes a transfer
  between two of its accounts whole.
- `--row <id>` (repeatable) names a row a person or an agent entered, or an
  imported row, by the id of any row of its correction chain (the one the
  register shows is fine; a reversal's id is refused with the id of the row
  it corrects, to name instead). A bank transaction is refused (`purge-feed-rows`
  rebuilds those from the archive), and so are Purser's own entries, each
  with the way that undoes it: a reconciliation adjustment (void it; a
  property's or a loan's value change: reverse it), a starting balance
  (`DELETE /accounts/{id}/starting-balance`), a schedule's instance (skip it
  in the schedule).

**What goes with them.**

- `--include-corrections`: each corrected row goes with its whole correction
  chain, whoever made it: a recategorization, a rule's categorization, a
  split, a conversion to a transfer (the other account's leg goes too, and
  the dry run says how much leaves that account). Without it a corrected row
  refuses; the dry run lists the rows a person or an agent corrected, whose
  choice is lost.
- A transfer linked from a selected row goes with it, and so does a row that
  carries a selected row on (a clone an earlier purge or unlink restored).
- A selected row that backs another account's split goes; that split stays,
  and no balance moves.
- A selected row that was **absorbed into a transfer** (the transfer was made
  from another account's row, and the selected row backed its leg on this
  account) takes that leg with it: left standing, the leg would count the
  money again when the better import brings the row back. With `--unlink`
  the transfer is **reverted to the rows it was made from**: a transfer Purser
  linked gives its rows back to their accounts, and a transfer a row was
  converted into goes, so that row is live again exactly as it was before the
  conversion (the conversion is lost, as a correction is). No other account's
  balance moves. A transfer that is its other side's only record stays as it
  was before the absorb, with its leg on this account unbacked again: one a
  person entered as a transfer (remove it with `--row`), one another import
  brought whole (name that batch too) or a pending bank transaction converted in place
  (unlink it and give it a category first). The dry run names every such
  transfer, kept or reverted, with the account, date and amount of its leg.
- A transfer with a leg on a purged account that **no row ever backed**
  (Purser made it from the other account's row, by a conversion or a
  transfer rule, or a person typed it), dated between the first and last
  selected row on that account, is not derived from the selection and stays.
  The replacement import brings that side of the money again, so the dry run
  names each one with its account, date and amount and what to do if the new
  data carries that side: unlink it (`POST
  /transactions/{id}/unlink-transfer`) when Purser linked it from rows,
  give it a category instead when it was converted from the other side's
  row, or remove it with `--row` when a person typed it. The apply's audit
  row lists them (`unbacked_transfers`).

**Rows outside the selection** are never lost. With `--unlink` (refused
without it): a row on another account linked into a removed transfer, or
backing a removed split the old way, comes back as a live row on its own account with
its status and identity, so that account's balance does not move; the dry run
names each and, for an imported row, the batch it belongs to (name that
batch too, with `--all-accounts`, to remove both sides). A bill a removed row
matched is expected again; a proposed match is rejected.

**An import's own entries on equity go with it:** the opening balances a file
import booked on `equity.opening_balances`, and the investment half's cash
rows and handover on `equity.securities`, with the corrections made to them
(a person's amended amount needs `--include-corrections`). The dry run
counts them, and an account's starting balance gives way to a removed
opening balance as to any removed row. A batch whose rows correct rows
outside the selection, such as the batch a `move-opening-balances` run
writes, is refused with the batch that holds those rows: purge that one
with `--include-corrections`. The holdings an investment import recorded (share counts,
splits, closes) are not ledger rows and stay; the dry run says so.

**Always refused:** a row on a closed account, a securities trade's cash
(a trade a person recorded), any other leg on an `equity` account that no
import booked itself (a row marked as a securities trade, a true-up, an
asset's value), and Purser's own entries listed above.

**The dry run** prints the rows that go (corrections, linked transfers,
reverted transfers, restored rows), and for every account touched: the number of rows, how much
its balance changes and from which date, its starting balance before and
after, and whether the bank comparison changes. An account with a starting balance from
the bank keeps every balance from the first bank transaction on, because the starting
balance grows back by what was removed before it; without one, the balance
moves by the removed sum until better history replaces it.

Each list prints its first 10 entries and says so (`showing 10 of 33; --full
lists every one`), the rows named with `--row` and the rows a person or an
agent corrected included; `--full` prints every entry of every list, in the dry run
and in the apply's list of restored rows (with the account, date and amount of
each, and the new id it got).

`--apply` (alias `--yes`) **hard-deletes** every row of that plan, whatever
its status, so the next import of the same rows is not taken for a
duplicate; payees only those rows used go too, and so do open inbox
suggestions drawn only from them. It locks the accounts and holds every
other write to the ledger (a sync, an import, an edit) until it commits: it
asks for the ledger without waiting, tries again while another write is in
progress, and after 30 seconds refuses with nothing changed. A write that
waited for it and finds its row gone is refused. Under those locks it
recomputes the plan, refuses if it no longer matches the plan this run
printed, and rolls back if the delete would remove anything else or cut a
link the plan did not list. Any number of rows goes in one transaction.
Each run is audited on every account it touches and emits
`account.retired_rows_purged` per account; the raw archive is never touched.
See [Replace an earlier import](../../how-to/import-qif-csv/#replace-an-earlier-import).

### purser admin connect-link

Print the "Connect a device" link for the native Purser apps: the HTTPS
address, the fingerprint of Purser's own certificate authority, and the link
as a QR code to scan from the terminal (`--no-qr` leaves it out; the code is
drawn for a dark terminal background, `--invert` draws it for a light one,
or copy the link instead). Before printing, it connects to the HTTPS port on
this machine and checks that the certificate served there comes from the
authority whose fingerprint it prints; otherwise it stops with an `error:`
line saying why (nothing answers, or another certificate). It is the
link **Settings**, **Agents & API**, **Signed-in devices** shows, read on the host
instead, so pairing, or checking the fingerprint an app shows, does not depend
on the network between your browser and Purser:

```bash
docker compose exec purser purser admin connect-link
```

Read only. It stops with an `error:` line when HTTPS is off
(`PURSER_HTTPS_PORT=0`) or before the first `purser serve` has created the
authority.

### purser admin rotate-key

Re-encrypt every encrypted column under a new primary key. Run with both
keys configured — `PURSER_ENCRYPTION_KEY="<new>,<old>"`, or `<new>,<old>` in
the file `PURSER_ENCRYPTION_KEY_FILE` names — and ciphertexts re-wrap without
exposing plaintext; blind indexes and content hashes stay byte-identical.
Drop the old key afterwards. It re-encrypts the private key of Purser's own
certificate authority with the rest, but does not replace the authority:
paired apps keep working, and a compromised authority is replaced as
[Replace Purser's certificate authority](../../explanation/security/#replace-pursers-certificate-authority)
says.

**Every running Purser process must hold both keys before you run it.**
Restart `serve` (and `worker`, if you run one) with the two-key value first,
or stop them. The command re-encrypts everything in one transaction; from
then on a process that still holds only the old key cannot read anything
(its scheduled jobs fail, and the log says
`webhooks.key_mismatch`) until it is restarted. Nothing is lost by
that: agents' event subscriptions are held, not ended, and their deliveries
resume after the restart. Restart the processes with both keys close
together: one still on the old key alone cannot read what one already
restarted writes, and a delivery it cannot read is given up after 24 hours.
Afterwards, remove the old key and restart every process once more. The steps are in
[Rotate the encryption key](../../how-to/backup-restore/#rotate-the-encryption-key).
