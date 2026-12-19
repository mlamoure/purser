<p align="center">
  <img src="docs/public/favicon.svg" width="88" alt="">
</p>

<h1 align="center">Purser</h1>

<p align="center">
  <strong>Self-hosted personal finance, with a web app, a Linux preview and room for your own AI agent.</strong>
</p>

<p align="center">
  <a href="https://mlamoure.github.io/purser/">Documentation</a>
  ·
  <a href="#choose-your-client">Choose your client</a>
  ·
  <a href="#get-started">Get started</a>
  ·
  <a href="https://mlamoure.github.io/purser/reference/mcp-tools/">MCP tools</a>
  ·
  <a href="https://github.com/mlamoure/purser/issues">Issues</a>
</p>

<p align="center">
  <a href="https://github.com/mlamoure/purser/releases/latest"><img src="https://img.shields.io/github/v/release/mlamoure/purser?label=release" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue" alt="License: PolyForm Noncommercial 1.0.0"></a>
  <a href="https://github.com/mlamoure/purser/pkgs/container/purser"><img src="https://img.shields.io/badge/image-linux%2Famd64%20%7C%20arm64-blue" alt="Container image for linux/amd64 and linux/arm64"></a>
</p>

Track spending, reconcile statements and see whether your next paycheck
will cover the bills. Purser keeps your accounts, budgets and investments
on a server you control. Work directly in the app or ask your own AI agent
questions about the same records over MCP or REST.

## Choose your client

[Set up the server](#get-started) once. Your apps share the same accounts
and balances, so you can switch between them without importing anything again.

| App | How to get started |
| --- | --- |
| **Web** | Open your Purser server in a browser. The web app is included and handles first-time setup. |
| **[Purser for Linux](https://github.com/mlamoure/purser-desktop-linux)** | **Early preview.** [Download the Flatpak](https://github.com/mlamoure/purser-desktop-linux/releases) for keyboard shortcuts and live updates on your desktop. |
| **Purser for Mac** | **Coming soon.** You can already run the server and use the web app on a Mac. |

On Linux, we recommend trying the preview after setup. Sign-in requires
[HTTPS](https://mlamoure.github.io/purser/how-to/reverse-proxy/) with a
certificate your desktop and browser trust. Open **Settings →
Agents & API → Signed-in devices → Connect a device** in the web app.
[Follow the pairing guide](https://mlamoure.github.io/purser/how-to/clients/)
to check the server address and sign in.

## Ask your agent about your money

<p align="center">
  <img src="docs/public/screenshots/conversation.png" width="720" alt="An example conversation with an agent connected to Purser. Asked for net worth, it answers with the total, assets and liabilities from the net_worth tool. Asked whether checking will stay above $500 for the next month, it answers yes with the lowest projected balance from forecast_balance. Asked whether anything needs a decision, it answers one problem to settle and one recommendation: a reconciliation adjustment to accept or categorize, and a monthly charge Purser detected and offers to add to the forecast, with a link to open both in Purser.">
</p>

<p align="center">
  <em>An example on Purser's built-in demo data. The figures are the ones
  Purser's tools returned; your agent words the answers its own way.</em>
</p>

Purser calculates the figures. You can use it without an AI subscription.
If you want a model to help categorize transactions, you can configure one
separately. That option is off by default.

## Ask your agent in the Purser UI

Your agent works inside Purser's web UI too. Point at a transaction, account,
budget line, bill or chart, ask a question or request a change, and read the
answer beside the page. Changed rows glow with their old values, and **Show
what changed** lists every write. It is your own agent, over MCP or REST with
the token it already has, so there is nothing new to trust. Requests wait in
the queue while it is away.

<p align="center">
  <img src="docs/public/screenshots/agent-ui.png" width="900" alt="The agent panel open beside a credit card register searched for Spotify. The person asked about the newest charge, and the agent, connected with an example token, answers that it is a monthly subscription of four 11.99 charges, links the earlier charges as reference chips and offers to track it as a monthly bill, with a follow-up box below.">
</p>

More: [Work with your agent in the Purser UI](https://mlamoure.github.io/purser/how-to/agent-ui/).

## What you can ask your agent

- *"How much did we spend on groceries last month, compared with the month before?"*
- *"What's our net worth, and how has it changed this year?"*
- *"Will checking stay above $500 until the end of the month?"*
- *"Which bills haven't come in yet?"*
- *"Help me set up a monthly budget from last year's spending."*
- *"Am I on budget this month, counting the bills still to come?"*
- *"Here's my card statement email. Set the payment to the statement balance."*
- *"Anything new or unusual since yesterday?"*
- *"What in Purser needs a decision from me?"*

## Get started

Give your agent this instruction and it installs Purser for you:

```text
Set up Purser for me by following https://mlamoure.github.io/purser/tutorials/ai-setup/
```

In the web app, create the admin account and save your encryption key.
You can connect your bank, import records and give an agent access now
or later. Then [choose your client](#choose-your-client).

The Purser server runs with Docker on Linux (amd64 or arm64) and on Macs with Apple
Silicon, or on Kubernetes with its Helm chart. With Docker, you use it on
that machine or from other machines on your home
network. On a Mac without Docker, the guide's script installs it first; on
Linux, install Docker beforehand.

Prefer to do it by hand? Follow the
[Quickstart](https://mlamoure.github.io/purser/tutorials/quickstart/).

Running Kubernetes? Install the Helm chart instead:
[Deploy on Kubernetes with Helm](https://mlamoure.github.io/purser/how-to/kubernetes-helm/).
Every release is tested on both Docker Compose and Kubernetes.

## Is Purser for you?

Purser is a good fit if you:

- already use an AI agent and want it to answer questions about your money
  from real records, not from a pasted export;
- want your financial data on your own hardware, with no cloud account;
- can run Docker or Kubernetes, or have an agent that can;
- are coming from Quicken or a spreadsheet and want to bring your history
  along (a Quicken for Mac file read directly, or QIF and CSV imports).

You can manage your records directly in the browser. If you prefer a
native app, check the [client guide](https://mlamoure.github.io/purser/how-to/clients/)
for the features available in the Linux preview.

Bank sync is optional and uses [SimpleFIN Bridge](https://bridge.simplefin.org/),
a separate paid service; check that it covers your banks. Without it you can
import files or enter transactions.

## How it fits together

<p align="center">
  <img src="docs/public/architecture.svg" width="830" alt="How Purser fits together. Step 1: you ask your AI agent a question. Step 2: the agent asks Purser, which runs on your own computer or server. Step 3: Purser returns exact figures, worked out from your financial records, which are stored on the same machine and encrypted, with no cloud account. Step 4: the agent answers you. Separately, Purser can sync transactions from your banks through SimpleFIN Bridge.">
</p>

Purser and your records stay on your own machine. Your agent talks to Purser
over MCP or REST with a scoped token, and uses whichever model you choose.
Purser fetches bank data itself, over HTTPS, and calls a model only if you
turn on the optional categorization.

- **Privately hosted.** Bank data is stored on your server, with sensitive
  fields encrypted at rest. There is no Purser cloud account.
- **Scoped access.** Give an agent read access, or read and write access.
  Creating tokens and changing configuration need a separate admin scope.
- **Exact answers, computed by Purser.** Tools return totals, balances, net
  worth and forecasts, so the agent never adds up rows itself.
- **An audit log** of what each agent was given and what it changed.
  Corrections to posted transactions keep the original entry and its history.

More: [Security model](https://mlamoure.github.io/purser/explanation/security/)
and [Encryption at rest](https://mlamoure.github.io/purser/explanation/encryption-at-rest/).

## Privacy: your agent asks only for what it needs

What your agent reads into its conversation may reach its model provider. So
on any call, your agent can ask Purser to leave out the payee names,
descriptions or individual amounts that the question doesn't need. *"How many
times did we eat out this month?"* needs a count, not the restaurants: Purser
removes the details before the answer leaves your server and says what it
removed. Totals and balances stay exact, and to show you the rows themselves
the agent sends a link that opens them in Purser.

Nothing is withheld unless the agent asks, because most financial questions
need some detail. It is a privacy aid, not an access control: token scopes
decide what an agent can read. The audit log marks every call **Privacy used**
or **Identifiable**, so you can see when your details were shared.

![Audit log: two reads by the same agent, the newer marked Privacy used (merchant references only) and the earlier marked Identifiable (merchant names and individual amounts)](docs/public/screenshots/audit.png)

How it works, with examples:
[Privacy and agents](https://mlamoure.github.io/purser/explanation/privacy-and-agents/).

## Features

**Accounts and imports**

- [Bank sync](https://mlamoure.github.io/purser/how-to/simplefin/) for checking, savings, credit cards and brokerage accounts.
- [QIF and CSV imports](https://mlamoure.github.io/purser/how-to/import-qif-csv/) with a preview and duplicate detection.
- [Quicken for Mac import](https://mlamoure.github.io/purser/how-to/move-from-quicken-mac/) that reads the data file directly and brings over every account, split and transfer, with a report that compares each balance to Quicken's.
- [Investments](https://mlamoure.github.io/purser/how-to/manual-holdings/) priced daily and counted in net worth, with [tax lots and equity awards](https://mlamoure.github.io/purser/how-to/lots-and-awards/): each lot's cost, gain and term, and the vests still to come.
- Portfolio performance, target allocations and a preview of gains by lot before you sell.
- [Mortgages and loans](https://mlamoure.github.io/purser/how-to/track-a-loan/) with their terms, interest paid and still to pay, a payoff comparison of your payments against the required ones, and the equity they leave in your home.
- [Property and other assets](https://mlamoure.github.io/purser/how-to/hand-valued-assets/) you value yourself.
- A [balance check](https://mlamoure.github.io/purser/how-to/reconcile-an-account/#preview-then-reconcile) of the Purser balance against the bank's online balance, and optional [card credit limits](https://mlamoure.github.io/purser/explanation/forecasting/#credit-limit).

**Ledger**

- [Balanced entries](https://mlamoure.github.io/purser/explanation/ledger/) that keep the original bank records, so every transaction can be traced.
- [Reconciliation](https://mlamoure.github.io/purser/how-to/reconcile-an-account/) against your statements, and [clear marks for cleared and uncleared transactions](https://mlamoure.github.io/purser/explanation/matching/#register-views) on each row with a **Not cleared** view of what the bank has yet to show.
- [Transfers](https://mlamoure.github.io/purser/how-to/transfers/) between your own accounts, linked and left out of spending totals.
- [Categories, rules](https://mlamoure.github.io/purser/how-to/rules/) and [search](https://mlamoure.github.io/purser/how-to/search-transactions/) across every account.

**Bills, forecasts and budgets**

- [Recurring bills and income](https://mlamoure.github.io/purser/how-to/schedules-and-bills/), detected or entered, matched to incoming transactions and confirmed automatically within limits you set.
- Late bills and price changes are flagged, and card payments follow the statement balance.
- [Cash-flow forecasts](https://mlamoure.github.io/purser/explanation/forecasting/) that warn when a balance will fall below your minimum or a card will go over its limit.
- [Budgets](https://mlamoure.github.io/purser/how-to/budgets/) by month or year, built with your agent from your spending history.

**Working with your agent**

- [Ask from the Purser UI](https://mlamoure.github.io/purser/how-to/agent-ui/) about anything on screen, and review what your agent changed.
- [One answer for what needs your attention](https://mlamoure.github.io/purser/how-to/decide-from-a-chat/), with the decisions ready to make in the conversation.
- [Events](https://mlamoure.github.io/purser/how-to/watch-for-events/) such as a late bill or a projected shortfall, by polling or signed webhook.
- [Ask me before](https://mlamoure.github.io/purser/how-to/ask-before-writes/): an optional confirmation in your agent's app before consequential writes.
- [Skills served by Purser](https://mlamoure.github.io/purser/how-to/agent-skills/), so your agent's instructions match the version you run.

## The Purser UI

Review transactions, adjust a budget or compare your portfolio with a
benchmark in the web app. It follows your system's light or dark appearance,
or the one you choose. These screenshots use synthetic demonstration data.

The [agent panel](#ask-your-agent-in-the-purser-ui) brings your agent into
these pages.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/public/screenshots/dashboard-dark.png">
    <img src="docs/public/screenshots/dashboard.png" width="720" alt="The Overview, in the light or dark appearance to match yours, beside the sidebar with the sections and every account with its balance, grouped as Banking, Credit cards, Investments, Property and Loans. The page shows net worth with its chart over the past year, assets and liabilities; the Needs attention card with one problem, its Reconciliation adjustments tab open on the Checking account with Open in register, and a Recommendations tab; this month's spending by category against the budget; the bills, paychecks and transfers coming up; and the newest transactions">
  </picture>
</p>

**Overview:** net worth over time, a preview of what needs your attention,
this month's spending, what is coming up and your newest transactions. The
sidebar lists every account by kind, with a subtotal for each group.

<p align="center">
  <img src="docs/public/screenshots/needs-attention.png" width="720" alt="The Needs attention page: chips that filter by type, All with the problems and decisions first, then a Recommendations row and a Done for you row; below, a late bill with its actions (Mark paid, Change expected date, More), an entry the bank never matched and a reconciliation adjustment marked as problems, a payment that came in different from its schedule with Confirm and Not this one, a recurring charge Purser detected with Create scheduled transaction, and a bill confirmed automatically with Send to review">
</p>

**Needs attention:** everything that waits for you on one page, problems
first, then decisions, then optional recommendations. The number on its link
counts only what needs you.

<p align="center">
  <img src="docs/public/screenshots/account.png" width="720" alt="A synced checking account with the Purser and online balances, the Not cleared shortcut, the full difference, and a register with clearing marks">
</p>

**Accounts over time:** synced accounts compare the Purser and online balances
for today. Each account has a chart of its balance and,
for checking, savings, cash and card accounts, its forecast: the history up to
today, then the bills and paychecks ahead as a dashed line. A brokerage
account also lists its holdings, with unrealized gains and each holding's
share of the account.

<p align="center">
  <img src="docs/public/screenshots/loan.png" width="720" alt="A mortgage's page: the Loan card with a 3.25% fixed rate, the scheduled and required monthly payments, the next due date, interest paid to date and this year, interest still to pay and the projected payoff; below, the Payoff chart of the balance and the cumulative interest, each as recorded so far and then on your schedule and on the required payments, beside the original schedule's balance, a comparison table in which your schedule pays off sooner with less interest, and a what-if form for extra or one-time payments">
</p>

**Mortgages and loans:** a loan's terms give its interest paid and still to
pay and its projected payoff. The Payoff chart follows the balance and the
interest paid so far on the payments you schedule and on the required ones,
beside the original schedule, and a what-if tries an extra or one-time
payment without saving anything.

<p align="center">
  <img src="docs/public/screenshots/holding.png" width="720" alt="A holding's page for an employer's stock: shares, value, cost basis and unrealized gain; its lots, each from a restricted stock unit vest, with shares, cost per share, basis, value, gain and short or long term; and the Vesting card with the units vested, withheld for tax and delivered, the next vest and the schedule still to come">
</p>

**Holdings:** each holding's tax lots with their cost, gain and term, and for
an equity award the vests delivered, the shares withheld for tax and the
vests still to come.

<details>
<summary>More screenshots: transactions, spending, bills and income, budgets, the register, home equity and agent access</summary>

<br>

![The Transactions page with search, filters, each row's account, and clearing marks for synced accounts](docs/public/screenshots/transactions.png)

**Transactions:** every account in one list, with search and filters, and
each row editable where it is.

![The Spending page for this month: income, spending and what was left over, each against the month before; spending month by month as a bar chart; and where it went by category, each with its share, the change from the month before and a link to its transactions](docs/public/screenshots/spending.png)

**Spending:** where the month's money went, by category or by payee, against
the months before. Use **Account filters** to include or exclude individual
accounts and account types across the report and its transaction links.

![Bills and income: the checking account's scheduled transactions with payee or account, category, how often each repeats, amount, next due date and status, and a link to that account's forecast](docs/public/screenshots/schedules.png)

**Bills & income:** the bills, paychecks and transfers behind each account's
forecast, each account linking to its forecast.

![Budgets: a month's spending and income against the active budget, one bar per line with the lines over budget in red and a yearly line judged on the year to date, above the lines table with a sub-allocation, its everything-else row and the year to date](docs/public/screenshots/budgets.png)

**Budgets:** targets on your categories against what you actually spent and
received, with the lines that went over.

![The checking account's Not cleared view listing two transactions and their total](docs/public/screenshots/register.png)

**Record inspection:** transactions, balances and transfer links.

![The Equity card on a house's page: its value less the mortgage, the share owned and the loan to value, a chart of equity and the amount owed from the purchase to the loan's end, and what built the equity: the down payment, principal paid down, change in value and improvements](docs/public/screenshots/equity.png)

**Home equity:** what the loans a property secures leave of its value, over
time, and what built it.

![Creating a scoped API token under Settings, Agents & API](docs/public/screenshots/tokens.png)

**Access:** create scoped agent tokens under Settings, Agents & API.

</details>

## Documentation

Everything is at https://mlamoure.github.io/purser/. Good places to start:

- [Connect an agent](https://mlamoure.github.io/purser/how-to/connect-an-agent/) and
  [give it Purser's skills](https://mlamoure.github.io/purser/how-to/agent-skills/)
  (agents that load skills can also use [`skills/purser/SKILL.md`](skills/purser/SKILL.md))
- [MCP tools](https://mlamoure.github.io/purser/reference/mcp-tools/) and the
  [REST API](https://mlamoure.github.io/purser/reference/rest-api/)
- [Run with Docker Compose](https://mlamoure.github.io/purser/how-to/docker-compose/),
  [deploy on Kubernetes with Helm](https://mlamoure.github.io/purser/how-to/kubernetes-helm/) and
  [put Purser behind a reverse proxy](https://mlamoure.github.io/purser/how-to/reverse-proxy/)
- [Backup and restore](https://mlamoure.github.io/purser/how-to/backup-restore/)
- [Privacy and agents](https://mlamoure.github.io/purser/explanation/privacy-and-agents/),
  the [security model](https://mlamoure.github.io/purser/explanation/security/) and the
  [ledger](https://mlamoure.github.io/purser/explanation/ledger/)

## Questions, bugs and ideas

Questions, bugs and ideas are all welcome in
[GitHub Issues](https://github.com/mlamoure/purser/issues). Pull requests are
welcome too; the maintainer applies accepted changes upstream.

Report security problems privately through **Report a vulnerability** on the
[Security tab](https://github.com/mlamoure/purser/security). The
[security policy](.github/SECURITY.md) also describes the checks every release
passes.

## License

Beginning with v2026.12.2, Purser uses the [PolyForm Noncommercial License 1.0.0](LICENSE).
Individuals can self-host Purser for household finances. Commercial use outside the
license grant requires separate permission from the copyright holder. Earlier releases
remain under AGPL-3.0-only. Third-party components and their licences are
listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
