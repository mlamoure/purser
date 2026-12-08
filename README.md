<p align="center">
  <img src="docs/public/favicon.svg" width="88" alt="">
</p>

<h1 align="center">Purser</h1>

<p align="center">
  <strong>The privately hosted finance back-end, designed for use by your personal AI Agent.</strong>
</p>

<p align="center">
  <a href="https://mlamoure.github.io/purser/">Documentation</a>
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

Ask the AI agent you already use about your money and get exact answers.
Purser is the finance engine behind that: it syncs your bank accounts,
categorizes transactions, tracks bills, reconciles statements, forecasts cash
flow, keeps budgets and values investments, all on your own hardware. Your
agent reaches it over MCP or REST. A web UI covers setup, access and looking
at your records.

<p align="center">
  <img src="docs/public/screenshots/conversation.png" width="720" alt="An example conversation with an agent connected to Purser. Asked for net worth, it answers with the total, assets and liabilities from the net_worth tool. Asked whether checking will stay above $500 for the next month, it answers yes with the lowest projected balance from forecast_balance. Asked whether anything needs a decision, it answers one problem to settle and one recommendation: a reconciliation adjustment to accept or categorize, and a monthly charge Purser detected and offers to add to the forecast, with a link to open both in Purser.">
</p>

<p align="center">
  <em>An example on Purser's built-in demo data. The figures are the ones
  Purser's tools returned; your agent words the answers its own way.</em>
</p>

Purser does the arithmetic and your agent does the talking. Purser is not an
AI and needs no AI subscription. An optional integration can call a model you
configure to categorize transactions; it is off by default.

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

You stay in charge of the parts that matter: in Purser's setup page you create
the admin account, store your encryption key, connect your bank and create the
agent's access token. The page shows the steps for your client (Claude Code,
Claude Desktop, Codex, Gemini, OpenClaw and others).

Purser runs with Docker on Linux (amd64 or arm64) and on Macs with Apple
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

It is probably not for you if you want a budgeting app you click through
every day or a mobile app: the Purser UI covers setup, access and looking at
your records, and the day-to-day work happens in your agent.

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
- [Investments](https://mlamoure.github.io/purser/how-to/manual-holdings/) priced daily and counted in net worth, with [tax lots and equity awards](https://mlamoure.github.io/purser/how-to/lots-and-awards/).
- [Property, loans and other assets](https://mlamoure.github.io/purser/how-to/hand-valued-assets/) you value yourself.

**Ledger**

- [Balanced entries](https://mlamoure.github.io/purser/explanation/ledger/) that keep the original bank records, so every transaction can be traced.
- [Reconciliation](https://mlamoure.github.io/purser/how-to/reconcile-an-account/) against your statements.
- [Transfers](https://mlamoure.github.io/purser/how-to/transfers/) between your own accounts, linked and left out of spending totals.
- [Categories, rules](https://mlamoure.github.io/purser/how-to/rules/) and [search](https://mlamoure.github.io/purser/how-to/search-transactions/) across every account.

**Bills, forecasts and budgets**

- [Recurring bills and income](https://mlamoure.github.io/purser/how-to/schedules-and-bills/), detected or entered, matched to incoming transactions and confirmed automatically within limits you set.
- Late bills and price changes are flagged, and card payments follow the statement balance.
- [Cash-flow forecasts](https://mlamoure.github.io/purser/explanation/forecasting/) that warn when a balance will fall below your floor.
- [Budgets](https://mlamoure.github.io/purser/how-to/budgets/) by month or year, built with your agent from your spending history.

**Working with your agent**

- [One answer for what needs your attention](https://mlamoure.github.io/purser/how-to/decide-from-a-chat/), with the decisions ready to make in the conversation.
- [Events](https://mlamoure.github.io/purser/how-to/watch-for-events/) such as a late bill or a projected shortfall, by polling or signed webhook.
- [Ask me before](https://mlamoure.github.io/purser/how-to/ask-before-writes/): an optional confirmation in your agent's app before consequential writes.
- [Skills served by Purser](https://mlamoure.github.io/purser/how-to/agent-skills/), so your agent's instructions match the version you run.

## The Purser UI

Day-to-day work happens through your agent. The web UI is for setup,
connections, settings, tokens and auditing, and for looking at accounts and
records directly. It follows your system's light or dark appearance, or the
one you choose. These screenshots use synthetic demonstration data.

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
  <img src="docs/public/screenshots/account.png" width="720" alt="A brokerage account: its balance history over the past year with a History range switch and a Forecast switch, then its holdings: the securities, unrealized gain and cash, each holding's share of the account, and a table of shares, price, value, gain and weight with the total">
</p>

**Accounts over time:** each account opens with a chart of its balance and,
for checking, savings, cash and card accounts, its forecast: the history up to
today, then the bills and paychecks ahead as a dashed line. A brokerage
account also lists its holdings, with unrealized gains and each holding's
share of the account.

<details>
<summary>More screenshots: transactions, spending, bills and income, budgets, the register and agent access</summary>

<br>

![The Transactions page: every account's transactions, newest first, with a search box, filters by account, category, status and dates, Needs review and Add transaction; each row shows its account, a category you can change and a More actions menu, and the newest is tagged Manual entry](docs/public/screenshots/transactions.png)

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

![The checking account's register: its balance over the past three months and its forecast for the next 30 days above its transactions, with search, filters, Needs review, Show voided and Add transaction; the newest row, entered by hand and tagged Manual entry, has its More actions menu open with Edit, Mark paid and Delete, and the next is a reconciliation adjustment marked Needs review with Accept](docs/public/screenshots/register.png)

**Record inspection:** transactions, balances and transfer links.

![Settings, Agents & API, with its Tokens, Sign-ins, Events and Ask me before tabs: where agents connect, creating a token with its scopes, and the list of API tokens](docs/public/screenshots/tokens.png)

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
