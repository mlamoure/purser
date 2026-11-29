# Purser

**The privately hosted finance back-end, designed for use by your personal AI Agent.**

Purser syncs bank accounts, categorizes transactions, tracks bills, reconciles
statements, forecasts cash flow and values investments. It is mostly headless:
you work through your own AI agent over MCP or REST. A web UI provides the
administrative controls for setup, configuration, access and record inspection.

Purser is not an AI. It is an AI enablement engine: it stores financial data,
performs calculations and provides tools for your agent to use. Purser requires
no AI subscription. An optional integration can call a model you configure to
categorize transactions; it is off by default.

You choose what to share with your agent. Purser provides access scopes,
privacy on each call and an audit log; it does not prescribe how much financial
information you should share.

**Documentation:** https://mlamoure.github.io/purser/

## Hosting and access

- **Privately hosted.** Purser runs on your own hardware with Docker. Bank
  data is stored on your server, with sensitive fields encrypted at rest.
  There is no Purser cloud account.
- **Scoped access.** Give an agent read access or read and write access.
  Token creation and configuration require a separate admin scope.
- **Privacy on request.** Your agent can ask Purser to leave payee names,
  descriptions and individual amounts out of any answer that doesn't need
  them, over MCP or the REST API; see [Privacy: your agent asks only for what
  it needs](#privacy-your-agent-asks-only-for-what-it-needs).
- **Server-side calculations.** Tools return totals, balances, net worth and
  forecasts without requiring the agent to read every transaction. An agent
  can also link to records for you to inspect in Purser.
- **Auditing.** The Data shared view identifies integrations, returned field
  inventories, coverage, omissions and outcomes, with filters and exports.
  Every call says whether the agent used privacy or the answer returned
  identifiable payees, descriptions or amounts.
  Older entries and incomplete evidence are labeled explicitly. Integration
  responses are recorded before release; a capture error withholds the response,
  although a requested write may already have completed. Posted transactions
  are corrected through linked reversal and replacement entries.

```mermaid
flowchart LR
  subgraph local["Your server (local)"]
    P[Purser] <--> DB[(Purser database<br/>PostgreSQL)]
  end
  subgraph either["Local or hosted: your choice"]
    A[Personal agent] --> M[AI model]
  end
  S["SimpleFIN Bridge<br/>(hosted, optional)"] -- "bank data, fetched by Purser over HTTPS" --> P
  A -- "MCP / REST, scoped token" --> P
  P -. "optional categorization<br/>(off by default)" .-> M
```

Purser and its database run on your server. Your agent reaches Purser with a
scoped token and uses whichever model you choose; Purser itself calls a model
only if you configure one.

## Privacy: your agent asks only for what it needs

What your agent reads into its conversation may reach its model provider. So
on any call, over MCP or the REST API, your agent can ask Purser to leave out
the payee names, descriptions or individual amounts that the question doesn't
need. Purser removes them before the answer leaves your server and says what
it removed.

- *"How many times did we eat out this month?"* The agent asks for the dining
  rows with `withhold: ["payee", "description", "amount"]` and counts them.
  Payees arrive as stable references such as `py_8k2mq4x7ra`, which the agent
  can still filter and act with, and the answer lists what was left out.
- *"Who did we pay most at restaurants?"* That needs payee names, so the agent
  asks without `withhold` and gets them.
- Totals and balances always stay exact. To show you the rows themselves, the
  agent sends a link that opens them in Purser, so the details reach you
  without passing through the model.

Nothing is withheld unless the agent asks: the choice is the agent's, call by
call, because most financial questions need some detail. It is a privacy aid,
not an access control (token scopes decide what an agent can read). The audit
log marks every call **Privacy used** or **Identifiable** and can filter on
either, so you can see when your financial details were shared.

![Audit log: two reads by the same agent, the newer marked Privacy used (merchant references only) and the earlier marked Identifiable (merchant names and individual amounts)](docs/public/screenshots/audit.png)

How it works in detail, with examples:
[Privacy and agents](https://mlamoure.github.io/purser/explanation/privacy-and-agents/).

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

## Features

### Accounts and imports

- **Bank sync** through [SimpleFIN Bridge](https://bridge.simplefin.org/) for checking, savings, credit cards and brokerage accounts.
- **QIF and CSV imports** with a preview and duplicate detection.
- **Investments:** holdings from your brokerage feed or entered in Purser, priced daily (Tiingo or EODHD, with an optional fallback provider) and included in net worth. A Holdings page shows every brokerage account's holdings with gains, weights and stale-price flags.
- **Tax lots and equity awards** for holdings entered in Purser: load a broker's lot list and vest schedule in one previewed step. Sales name the lots they draw on. Home includes potential value inside the Net worth and Assets cards when unvested awards exist; users without them see only current owned totals. Unvested awards remain outside owned net worth until vesting.

### Ledger and reconciliation

- **Balanced entries.** Transaction postings sum to zero per currency. Corrections to posted transactions preserve the original entry and its history.
- **Source records.** Original bank payloads are retained for tracing imported transactions.
- **Reconciliation** against account statements, including explicit cash-only reconciliation for manually tracked brokerage accounts.
- **Transfers** between your own accounts are linked and excluded from spending totals.

### Bills and forecasts

- **Recurring bills and income** are detected or entered as schedules, then matched to incoming transactions.
- **Occurrence estimates:** amount and date uncertainty are tracked separately, with evidence, original estimates and linked actuals. Fixed planning values can remain estimates, including projected slots without transaction IDs, without changing forecast amounts or dates. Confirm one payment without confirming later ones; ambiguous matches wait for review.
- **Automatic confirmation:** each schedule can confirm its own payments within an amount or percent you set, inside a date window, or always ask. What was confirmed automatically is listed, with Undo.
- **Late bills and price changes** are flagged. When a fixed bill posts at a new price, the schedule can alert you, ask before confirming, or ignore it.
- **Card payments follow the statement:** give a credit card its closing day and each payment is sized from the statement balance, the minimum due or a fixed amount, with later months estimated from past statements.
- **Cash-flow forecasts** use schedules to project account balances and flag balances below your chosen floor.

### Budgets

- **Budgets** set monthly or yearly targets on your existing categories, including seasonal amounts and income targets, so planned and actual savings come out of the same report. Budgets track spending; nothing is assigned or moved.
- **Built with your agent** from your spending history, and reported for any month, year or date range with the scheduled bills still to come. Lines that go over, or are about to, are flagged each day.
- **Scenarios:** keep several budgets and make one active. A Budgets page sets them up and charts budget against actual.

### Working with your agent

- **One answer for what needs attention:** your agent reads the Dashboard's Needs attention card in one call, with a link to each item and the available decisions ready to make. In an app that supports MCP Apps the card appears in the conversation and you decide there.
- **Events:** an agent runtime can [watch for events](https://mlamoure.github.io/purser/how-to/watch-for-events/) such as a late bill, a projected shortfall, a budget line going over or a bank login that needs you, by polling or by signed webhook, filtered by account, category or amount. Event payloads never carry a payee or a description.
- **Ask me before:** optionally have Purser [confirm a few consequential writes](https://mlamoure.github.io/purser/how-to/ask-before-writes/) with you in your agent's app before they happen. It is a courtesy confirmation, not a security boundary.
- **Skills served by Purser:** how-tos for the weekly review, budgets, bills and card statements, brokerage holdings, hand-valued assets, and splits and paychecks come from the running server, so your agent's instructions match its version.
- **Tool hints:** every MCP tool has a title and says whether it only reads, can destroy data or reaches your bank feed, so an agent app can ask you before the ones that matter.

### Categories, rules and notes

- **Categories** come with a default hierarchy you can edit.
- **Rules** categorize transactions and rename payees. Draft rules take effect when activated.
- **Review only when there is a reason:** a bank-sync transaction with no category, or a reconciliation adjustment you have not accepted. The suggestions inbox collects what Purser proposes: schedules, transfer links, splits, trade rules and price changes.
- **Search** across every account: words and phrases, filters such as `payee:`, `amount:>100` and `date:2026-10`, and typo tolerance on request (`amazn~`).
- **[Financial notes](https://mlamoure.github.io/purser/explanation/memories/)** keep context about your finances in one place, such as "the HOA bill is annual," for your agent to use.

## The admin interface

Day-to-day work happens through your AI agent. The web UI provides the
administrative controls for setup, connections, settings, tokens and auditing.
It also lets you inspect accounts and records directly. These screenshots use
synthetic demonstration data.

![Dashboard with net worth, Needs attention (a detected scheduled transaction, and the transactions that need review with their reasons) and accounts grouped as Banking, Credit cards, Investments, Property and Loans](docs/public/screenshots/dashboard.png)

**Needs attention:** review missing expected payments first, expand suggestions
by type, and open the exact account register for posted or pending review.
**Accounts** are grouped by kind (Banking, Credit cards, Investments, Property,
Loans), each group with its subtotal, on the Dashboard and on the Accounts page.

![A brokerage account: its balance history over the past year above the holdings table with gains, weights, cash and the total](docs/public/screenshots/account.png)

**Accounts over time:** each account page opens with a chart of its balance,
including holdings for brokerage accounts and valuations for loans. A
brokerage account also lists its holdings, with unrealized gains, each
holding's share of the account, and the cash.

| | |
|---|---|
| ![Settings, Agents & API: how Purser is reached, creating a token and the token list](docs/public/screenshots/tokens.png) **Access:** create scoped agent tokens under Settings, Agents & API | ![Account register with its balance chart, categories and transfer links](docs/public/screenshots/register.png) **Record inspection:** view transactions, balances and transfer links |

![Scheduled transactions: the account forecast above each account's schedules by payee and memo](docs/public/screenshots/schedules.png)

**Scheduled transactions:** the bills, paychecks and transfers behind the
forecast, by payee and memo, with the projected balance for each account.

![Budgets: a month's spending and income against the active budget, one bar per line with the lines over budget in red, above the lines table with a sub-allocation, its everything-else row and the year to date](docs/public/screenshots/budgets.png)

**Budgets:** targets on your categories against what you actually spent and
received, month by month or for the year, with the lines that went over.

The interface follows your system's light or dark appearance.

## Get started

Purser runs with Docker on Linux (amd64 or arm64) and on Macs with Apple
Silicon. You use it on that machine or from other machines on your home
network. To have your agent install it, give it this instruction:

```text
Set up Purser for me by following https://mlamoure.github.io/purser/tutorials/ai-setup/
```

The agent does the installing. You create the admin account, store your
encryption key, connect your bank and create the agent's access token in
Purser's setup page, which shows the steps for your client (Claude Code,
Claude Desktop, Codex, Gemini, OpenClaw and others). On a Mac without Docker,
the guide's script installs it first; on Linux, install Docker beforehand.

For manual installation, follow the [Quickstart](https://mlamoure.github.io/purser/tutorials/quickstart/).
Agents that load skills can also use [`skills/purser/SKILL.md`](skills/purser/SKILL.md);
a running Purser serves the same topic how-tos over MCP
([Give your agent Purser's skills](https://mlamoure.github.io/purser/how-to/agent-skills/)).

## Reference

- [REST API](https://mlamoure.github.io/purser/reference/rest-api/)
- [MCP tools](https://mlamoure.github.io/purser/reference/mcp-tools/)
- [Connect an agent](https://mlamoure.github.io/purser/how-to/connect-an-agent/)
- [Privacy and agents](https://mlamoure.github.io/purser/explanation/privacy-and-agents/)
- [Ledger](https://mlamoure.github.io/purser/explanation/ledger/)
- [Security model](https://mlamoure.github.io/purser/explanation/security/)
- [Encryption at rest](https://mlamoure.github.io/purser/explanation/encryption-at-rest/)
- [Run with Docker Compose](https://mlamoure.github.io/purser/how-to/docker-compose/)
- [Put Purser behind a reverse proxy](https://mlamoure.github.io/purser/how-to/reverse-proxy/)
- [Backup and restore](https://mlamoure.github.io/purser/how-to/backup-restore/)

## Bugs, ideas and security

Report bugs and ideas in [GitHub Issues](https://github.com/mlamoure/purser/issues).
Report security problems privately through **Report a vulnerability** on the
[Security tab](https://github.com/mlamoure/purser/security). Pull requests are
welcome; the maintainer applies accepted changes upstream.

## License

[AGPL-3.0-only](LICENSE). Third-party components and their licences are
listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Release security checks

Release qualification audits the locked Python runtime dependencies and scans
native amd64 and arm64 container images. The publication job scans the exact
digest again before creating the release tag. High and critical findings block
publication unless an unfixed finding has a reviewed, package-version-specific
exception in `.trivyignore.yaml`; exceptions expire and never hide an available
fix. Full scan reports remain available as workflow artifacts.

To reproduce locally on Linux, run `bash scripts/audit_python.sh` and
`bash scripts/scan_image.sh <image>`. Both write to `security-reports/`.
