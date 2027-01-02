---
title: Transactions and search
description: The Transactions page lists every account's transactions; one search syntax serves its search box, the register's, the REST q parameter and the agent's search_transactions tool — words, phrases, field scopes, tags, amounts, dates and statuses.
---

The **Transactions** page lists every account's transactions, newest first
until you sort by another column,
with its filters, search and order in the address so you can bookmark a view (a
link to the old `/search` page opens it; so does the sidebar's **Search every
account** box, with your search). Its search box, the one above every register, the `q` parameter of `GET /transactions` and the `q` argument of the
MCP tool `search_transactions` all read the same syntax. Every part of a search must match; there is no `OR`
(run two searches instead).

**Add transaction** records a manual transaction in an account you choose,
with an optional **Memo**: your own note, the line under the payee on every
list of transactions. A row's **bank text** (the text the bank or the imported
file gave it) is not shown on the row; it is in the row's **History**. Change a
memo from the row's **Edit transaction…**: it makes no correction, even on a
posted row. Agents set it with `set_memo` or `memo=` on `create_transaction` /
`update_transaction`, and over the API with `PUT /transactions/{id}/memo`.
On a synced account, it counts from its date and appears under **Not cleared**
until the bank's transaction matches it; on a checking, savings, cash or credit-card
account with no bank feed, until you mark it cleared. The status filter offers **All activity**,
**Posted only**, **Pending only**, **Not cleared** and **Upcoming**.
Planned rows in the results are shaded. Hover over one to read its status,
which a screen reader also announces.
On a list across accounts, each mark describes the account the row shows.
See [Register views](../../explanation/matching/#register-views).

## Enter a payee

As you type a payee, the ones you already have appear under the field, those
used in the same account first. Choose one with the arrow keys and Enter, or
with a click. A new name needs nothing special: keep typing. **Escape** closes
the list and keeps your text.

In **Add transaction**, a payee you choose from the list also fills
**Category or account** with the category last chosen for that payee's posted
transactions in this account, unless you already picked one. Change it before
you save if this one is different.

The list appears wherever you type a payee: adding or editing a transaction,
adding or editing a schedule, and editing a suggested schedule before you
create it.

## Select transactions and add them up

Press **Select** above an account's register or on the **Transactions** page.
Each row gets a checkbox, and the line above the list shows how many rows you
ticked and what they add up to: `12 selected · -$418.20`. It stays in view as
you scroll. Transactions in two currencies show two totals.

- **Several rows at once**: hold **Shift** and click to tick every row from the
  last one you ticked. The checkbox in the header ticks the rows on this page.
- **Every row of the view**: **Select All** takes the rows of every page that
  match your filters. Untick any you do not want.
- **Rows that are not added**: void transactions and ones with no amount are
  selected but add nothing. The line says how many, such as `2 not added`.

Moving to another page or sorting keeps the selection. Changing the view, a filter or the
search clears it. **Done** or **Escape** leaves selecting. Selecting changes no
transaction; **Tag…** does (below).

## Tag your transactions

A tag is a label you put on transactions to find them again, whatever their
category: a trip, a house project, what you claim back from work. A
transaction can have several. Tags never change a balance, a category's total
or a budget (see [Categories and tags](../../explanation/categories/#categories-and-tags)).

- **On one transaction**: use the **Tags** field in **Add transaction** or the
  row's **Edit transaction…**. Type to find a tag, or to create one. On a posted
  transaction a change of tags is saved at once and makes no correction.
- **On part of a transaction**: each line of a
  [split](../../how-to/split-transactions/) has its own **Tags** field.
- **On many at once**: [select](#select-transactions-and-add-them-up) them and
  press **Tag…**. A tick is a tag all of them have, a dash one that some have
  (or that is only on split lines), with the count beside it. Tick a tag to put it on all of them, clear it to
  take it off them and their split lines, and press **Apply**. A dash you leave alone changes nothing.
- **On a bill or a paycheck**: the **Tags** field in a
  [scheduled transaction's](../../how-to/schedules-and-bills/#rules-and-instances)
  form tags each transaction it enters or is matched to.
- **On new bank transactions**: ask your agent for a
  [rule](../../how-to/rules/) that adds a tag, such as "tag everything from City
  Power & Light as Lake house".
- **From a file**: the classes of a
  [QIF file](../../how-to/import-qif-csv/#classes-become-tags) and the tags of a
  [Quicken for Mac file](../../how-to/move-from-quicken-mac/#tags) arrive as tags.

A row shows its tags under the category, its split lines' tags among them.
Point at one to read its description; click it to list every transaction that
has it. On the **Transactions** page, **All tags** does the same, with **No
tag** for the ones without any, and `tag:maine` finds them in any search box. To
see what a tag adds up to, use the
[Spending page](../../how-to/review-spending/#compare-your-tags). The row's **History** says who put a
tag on or took one off, and when.

**Settings → Tags** lists your tags with how many transactions have each.
**New tag** makes one with a name, a colour and a description. A tag's menu
(**⋯**) has:

- **Edit…**: its transactions keep it under the new name.
- **Merge into…**: everything with this tag gets the other one, scheduled
  transactions and rules too, and this tag is deleted. Use it for two tags that mean the same.
- **Delete…**: says how many transactions, scheduled transactions and rules the
  tag comes off, then takes it off all of them. They stay, except a rule that
  does nothing but add this tag: it is deleted too.

## Words and phrases

| Search | Finds |
| --- | --- |
| `coffee` | rows whose payee, bank text or memo contains "coffee" |
| `star` | "Starbucks" too: a word matches anywhere inside the text, as you type |
| `whole foods` | rows containing both words, in any field and any order |
| `"whole foods"` | the exact phrase, in one field |
| `-refund` | leaves out the rows that match |

Case, accents and punctuation are ignored: `cafe` finds "Café", and `7-eleven`
and `7 eleven` are the same search. Letters and digits of every script are
kept, so a search in any language works.

## Typos

Searches are exact, so a count never changes behind your back. Ask for typo
tolerance on one word with a tilde: `starbuks~` also finds words one typo away
("starbucks": a letter missing, extra or wrong, or two letters swapped). It
works on words of 3 to 32 letters without digits, alone or after a field
(`payee:costko~`).

When a search of a single word finds nothing, Purser may answer "Did you mean
…?" with the query rewritten to a word one typo away that does occur in your
transactions. Agents receive it as `did_you_mean`, except when they withhold
payees or descriptions (bank text and memos), because the suggestion is a word from your own text.

A search can be up to 1,000 characters and 40 terms long; a longer one is
refused with a message saying so.

## Look in one field

| Search | Finds |
| --- | --- |
| `payee:costco` | the payee only |
| `desc:"card purchase"` | the bank text only (`description:` works too) |
| `memo:lunch` | the memos only: the row's own and its split lines' |
| `account:checking` | rows on an account whose name or path contains "checking" |
| `category:dining` | rows in a category whose name or path contains "dining", subcategories included |
| `tag:maine` | rows with the [tag](#tag-your-transactions) "maine", or, when no tag has exactly that name, with a tag whose name contains it, on the row or on a split line; `tag:"work expense"` for a name with a space |

Put a minus in front of any of them to exclude instead: `-payee:costco`,
`-category:groceries`, `-tag:maine`.

A word with a colon that is not one of these fields is ordinary text, because
bank text often contains colons (`REF:12345`). A field name one letter
off, such as `paye:`, is answered with an error that names the fields; put it
in quotes (`"paye:x"`) to search the text itself.

## Amounts, dates, statuses

| Search | Finds |
| --- | --- |
| `amount:42.10` | rows whose amount is 42.10, money in or out |
| `amount:>100`, `amount:<=20` | larger than 100, at most 20 |
| `amount:10..20` | from 10 to 20 (also `amount:10..` and `amount:..20`) |
| `is:debit`, `is:credit` | money out, money in |
| `date:2026` | a year; `date:2026-10` a month; `date:2026-10-05` a day |
| `date:>=2026-01-01` | from that day on (also `>`, `<`, `<=`) |
| `date:2026-01..2026-03` | from the start of January to the end of March |
| `status:pending` | one status, or several: `status:pending,posted` |
| `is:needs-review` | rows that [need review](../../how-to/review-new-transactions/): a bank transaction with no category, or a reconciliation adjustment |
| `-is:needs-review` | every row that does not need review; `category:uncategorized -is:needs-review status:pending,posted` lists the [imported rows with no category](../../how-to/review-new-transactions/#imported-rows-with-no-category) |

`amount:` compares the size of the amount, so it takes no minus sign. Combine
it with `is:debit` or `is:credit` for the direction. In an account register,
or when the `account` parameter names a real account, the returned `amount`
and both search filters use the signed net movement on that account. Two
split lines that add up to zero match `amount:0` and have neither direction.
Open the split to see the individual lines. When bank transactions match split
lines, those movements appear on the bank transactions. A transfer searched across
all accounts counts as both money out and money in.
Amounts may be written with a currency sign and thousands separators
(`amount:$1,200`).

Without a `status:` the register and the Transactions page show pending and
posted rows, with your entries still waiting for their bank transaction; `status:` and
the status menu both apply. A search's date range also combines
with the date fields beside the box.

## Sort order

Transactions are listed newest first. In an account's register and on the
**Transactions** page, click **Date**, **Payee**, **Category**, **Amount** or
**Cleared** (the check mark) to sort by that column, search or not. Click it
again to turn the order around.

| Column | First click |
| --- | --- |
| **Date** | newest first |
| **Payee**, **Category** | A to Z |
| **Amount** | the largest amount in first, the largest amount out last |
| **Cleared** | not cleared, then pending at the bank, then the rest |

Rows with no payee, or with no category (splits, transfers and Purser's own
entries, such as a value change), come last either way. In a register, the
**Balance** column is empty unless the rows are in date order, because each
figure is the balance after that row's date. Moving to the next page, a reload
and your browser's Back button keep the order, and so does a selection.

Over the API, `GET /transactions` takes
`sort` and `direction` (`desc`, the default, or `asc`), with any search or
filter:

| `sort` | Orders by |
| --- | --- |
| `date` | the date, newest first (the default) |
| `amount` | the amount, money out below money in; with no `account`, a transfer is money out |
| `category` | the category's name, ignoring case and accents |
| `cleared` | with `asc`: not cleared, then pending at the bank, then every other row |
| `payee` | the payee's name, ignoring case and accents |

Rows that tie are newest first in either direction, and rows with nothing in
the column come last in either direction, so `offset` and `limit` page through
any order. Splits, transfers (a loan payment included) and Purser's own
entries, such as a value change or a starting balance, have no category. Across
accounts in several currencies, `amount` orders by the bare number: 100 EUR
and 100 USD tie. Each row's `balance` is still the balance after that row in
date order: under another sort it is not a running column. `next_cursor` and
`after` page the default order only.

```
GET /transactions?account=assets.checking&sort=amount&direction=asc&limit=50
```

## Examples

- `blue cup amount:<10 date:2026-01`: small Blue Cup purchases in January 2026.
- `category:groceries -payee:"corner market" is:debit`: grocery spending
  anywhere but one store.
- `memo:reimbursable status:posted`: posted rows you marked reimbursable.

## Total some rows over the API

`POST /transactions/selection/totals` (read scope) answers what a selection
adds up to: the count, the total per currency, and how many of the rows had no
amount to add. It changes nothing. The selection is one of:

- **the rows you name**: `{"transaction_ids": ["...", "..."]}`, any number of
  them. Add `?account=...` to read each amount from that account's side;
- **every row a filter selects**: `{}` as the body, with the same query
  parameters as `GET /transactions` (`account`, `q`, `status` and the rest).
  `{"excluded_ids": ["..."]}` takes rows out again, as after a Select All.

```bash
curl -X POST 'https://purser.example.com/transactions/selection/totals?account=assets.checking&q=category:groceries%20date:2026-10' \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{}'
```

```json
{"count": 12, "totals": [{"currency": "USD", "total": "-418.2000"}], "without_amount": 0}
```

A row counts once, by the `amount` `GET /transactions` gives it for the same
`account`: a split by its whole amount, a transfer by that account's side. With
no `account`, a transfer counts as money out, a negative number, as the
Transactions page shows it; its `amount` in that list is the amount moved, a
positive number. `without_amount` counts the selected rows left out of the total: void
rows, and rows whose `amount` is null.

## Tags over the API

`GET /tags` lists the tags with their counts; `POST /tags`, `PATCH
/tags/{id}`, `DELETE /tags/{id}` and `POST /tags/{id}/merge` with `{"into":
"<tag id>"}` change them (write scope). A tag has a `name`, a `color` (`grey`,
`blue`, `teal`, `green`, `olive`, `amber`, `rust` or `pink`; left out, Purser
picks one) and an optional `description`.

- **On one transaction**: `PUT /transactions/{id}/tags` with `{"tags":
  ["maine", "gift"]}` replaces its tags. `tags` is also a field of `POST
  /transactions`, `POST /transactions/transfer` and `PATCH /transactions/{id}`.
- **On many**: `POST /transactions/selection/tags` takes a selection as the
  total above does, with `add` and `remove`.
- **To find them**: `GET /transactions?tag=maine`, or `tag:` in `q`. With
  `category` too, a split is found only when the tag covers a line of that
  category. `untagged=true` finds the ones with an amount no tag covers, income
  and transfers included; add `category=expenses` for spending alone.
- **To add them up**: `GET /spending/summary` and `GET /charts/spending` take
  `tag`, and the first groups by it with `group_by=tag` (see
  [API-first](../../explanation/api-first/)).

Name a tag by its `name`, in any case, or its `id`. It must exist: an unknown
name is refused with a 422 that names the nearest ones, so a typing mistake
never becomes a new tag. Rows carry `tags`, the transaction's own, and
`line_tags`, those only on lines of its split.

## For agents

`search_transactions` takes the same `q`, with `account`, `category`, `tag`,
`start`, `end` and `status` as separate arguments that combine with it. When payees are
withheld, the tool returns references such as `py_8k2mq4x7ra`: search by one
with `payee:py_8k2mq4x7ra` (or the reference on its own) to get exactly that
payee's rows. An unknown reference, or a malformed clause, is a tool error
that says how to write it. A one-word search that finds nothing may carry
`did_you_mean` (the query with a word one typo away that does occur); retry
with it, or add `~` to the word. It is left out when the call withholds payees
or descriptions. Totals stay exact; for sums use `spending_summary`, not the
rows.

Agents work with your tags by name. `list_tags` lists them, and every
transaction an agent reads carries the ones it has:

| You ask | The agent calls |
| --- | --- |
| "What did the Maine trip cost?" | `spending_summary(tag="Maine trip")` |
| "How did the lake house do this year against last?" | `spending_summary(tag="Lake house", period="this-year", baseline="last_year")` |
| "Which tags did we spend the most on this year?" | `spending_summary(group_by="tag", period="this-year")` |
| "List the work expenses over $100." | `search_transactions(q='tag:"work expense" amount:>100')` |
| "Tag those as Maine trip." | `set_tags(transaction_ids=[...], add=["Maine trip"])` |

`set_tags` takes up to 500 transactions and needs the `write` scope, as do
`tags` on `create_transaction` and on a line of `split_transaction`. A name no
tag has is refused with the nearest ones. An agent makes a new tag only with
`create_tag`.

Searching never changes what a response contains: withheld fields stay
withheld (see [Privacy and agents](../../explanation/privacy-and-agents/)).

## How it stays fast

Descriptions, memos and payee names are encrypted in the database, so the
server keeps a decrypted copy of them in its memory, never on disk, and finds
matches there before the database applies the other filters. See
[Encryption at rest](../../explanation/encryption-at-rest/#searching-and-deduplicating-encrypted-data).
