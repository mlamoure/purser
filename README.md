<p align="center">
  <img src="docs/public/favicon.svg" width="80" alt="">
</p>

<h1 align="center">Purser</h1>

<p align="center">
  <strong>Self-hosted personal finance software, built to work safely with your own AI agent.</strong>
</p>

<p align="center">
  <a href="https://mlamoure.github.io/purser/">Documentation</a>
  ·
  <a href="https://mlamoure.github.io/purser/reference/changelog/">Changelog</a>
  ·
  <a href="#install">Install</a>
  ·
  <a href="#what-your-agent-can-do-with-purser">AI skills</a>
  ·
  <a href="#whats-inside">What's inside</a>
  ·
  <a href="https://discord.gg/4YnFWRaSvq">Discord</a>
  ·
  <a href="https://github.com/mlamoure/purser/issues">Bugs and ideas</a>
</p>

<p align="center">
  <a href="https://github.com/mlamoure/purser/releases/latest"><img src="https://img.shields.io/github/v/release/mlamoure/purser?label=release" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-free%20for%20personal%20use-blue" alt="Licence: free for personal use, PolyForm Noncommercial 1.0.0"></a>
  <a href="#install"><img src="https://img.shields.io/badge/runs%20on-Docker%20%7C%20Kubernetes-blue" alt="Runs on Docker and Kubernetes"></a>
  <a href="https://github.com/mlamoure/purser/pkgs/container/purser"><img src="https://img.shields.io/badge/image-linux%2Famd64%20%7C%20arm64-blue" alt="Container image for linux/amd64 and linux/arm64"></a>
</p>

<p align="center">
  <img src="docs/public/screenshots/agent-ui.png" width="900" alt="A credit card register beside the agent panel. The conversation identifies the subscription in About and shows the memo edit in a Changed box below the agent’s answer.">
</p>

<p align="center">
  <em>Purser's web app with your agent open beside an account. Demo data.</em>
</p>

Purser is a complete replacement for Quicken that you run on your own computer
or server: bank sync, a register you can reconcile, bills, budgets, forecasts
and investments. Connect your own AI agent and use Purser's built-in skills
to review the week, match purchases to receipts or plan for upcoming bills.
Your bank connection and your records stay on your server.

## How it works

<p align="center">
  <img src="docs/public/architecture.svg" width="920" alt="How Purser works. Purser runs on your own computer or server: your records are encrypted, you set what each agent may see and change, and every agent call that reads or changes your finances is logged. The Purser apps reach it with your sign-in: the web app in any browser, Purser for Linux and Purser for Mac, with apps for Windows, iPhone and iPad coming soon. Your AI agent, such as OpenClaw, Claude, OpenAI Codex or Meta Muse, reaches it over MCP or REST with a token you create. Your banks are connected to Purser only, never to an AI provider. Bank sync is optional but recommended and runs through SimpleFIN, with Plaid coming soon.">
</p>

**Works with** Claude Code, Claude Desktop, Codex, Gemini CLI,
[OpenClaw](https://mlamoure.github.io/purser/how-to/connect-openclaw/),
[Meta Muse](https://mlamoure.github.io/purser/how-to/connect-muse/) and any
other MCP client that can reach your server. There is a REST API as well.
[Connect an agent](https://mlamoure.github.io/purser/how-to/connect-an-agent/)

Other ways of putting AI on your finances have you connect your bank accounts
to an AI provider. Purser keeps that connection on your server. Your agent
talks to Purser with a token you create, and sees only what it asks for and you
allow.

## Why Purser

- **A complete replacement for Quicken.** Accounts, reconciliation, bills and
  paychecks, budgets, cash-flow forecasts, investments with tax lots, mortgages
  and home equity, in your browser. Your Quicken history comes with you.
- **Connects to your own AI.** A command or a few lines of configuration add
  Purser to the agent you already use. Ask it to walk you through a task
  from your chat or from the account you're looking at in Purser.
- **Your data stays under your control.** Records stay on your hardware, with
  sensitive fields encrypted at rest. No Purser account, no Purser
  subscription. You choose the agent, the model and what it may see.

## What your agent can do with Purser

Purser ships [built-in agent skills](https://mlamoure.github.io/purser/how-to/agent-skills/)
for categorizing purchases, creating budgets from spending history, reviewing
bills and tracking investments. Your agent can load the instructions over MCP
or use the skill folder from your release.

When the bank lists only “Amazon”, the
[orders and receipts skill](https://mlamoure.github.io/purser/how-to/amazon-orders/)
uses order details to categorize purchases across cards, split mixed charges
and trace refunds. You can supply records or sign in yourself for an agent
with browser access. Purser never receives your Amazon credentials.

Your agent follows the instructions within the permissions you grant.
Purser needs no AI subscription. Everything works from the apps without an agent.

## What's inside

| Area | What you get |
| --- | --- |
| **Accounts** | [Bank sync](https://mlamoure.github.io/purser/how-to/bank-sync-providers/), [QIF and CSV imports](https://mlamoure.github.io/purser/how-to/import-qif-csv/), a [Quicken for Mac import](https://mlamoure.github.io/purser/how-to/move-from-quicken-mac/) that checks every balance, [reconciliation](https://mlamoure.github.io/purser/how-to/reconcile-an-account/) and linked [transfers](https://mlamoure.github.io/purser/how-to/transfers/). |
| **Bills and cash flow** | [Recurring bills and income](https://mlamoure.github.io/purser/how-to/schedules-and-bills/) detected and matched for you, late bills flagged, and a [cash-flow forecast](https://mlamoure.github.io/purser/explanation/forecasting/) that warns before a balance runs short. |
| **Budgets** | [Monthly or yearly budgets](https://mlamoure.github.io/purser/how-to/budgets/) on your own categories, drafted from your spending history. |
| **Investments** | [Holdings](https://mlamoure.github.io/purser/how-to/manual-holdings/) priced daily, [tax lots and equity awards](https://mlamoure.github.io/purser/how-to/lots-and-awards/), [crypto](https://mlamoure.github.io/purser/how-to/crypto/). |
| **Home and loans** | [Mortgages and loans](https://mlamoure.github.io/purser/how-to/track-a-loan/) with interest paid and still to pay, payoff what-ifs and [home equity](https://mlamoure.github.io/purser/how-to/track-a-loan/#see-how-your-equity-grew). |
| **Your agent** | [Ask about anything on screen](https://mlamoure.github.io/purser/how-to/agent-ui/), review every change, [approve consequential writes](https://mlamoure.github.io/purser/how-to/ask-before-writes/) and get [events](https://mlamoure.github.io/purser/how-to/watch-for-events/) such as a late bill. |

See each of these with screenshots in the
[tour on the docs site](https://mlamoure.github.io/purser/#what-it-does).

## Install

The easiest way is to give this to an agent with a terminal, such as Claude
Code or Codex:

```text
Set up Purser for me by following https://mlamoure.github.io/purser/tutorials/ai-setup/
```

For self-hosters:
[Quickstart with Docker Compose](https://mlamoure.github.io/purser/tutorials/quickstart/)
(Linux on amd64 or arm64, Apple Silicon Macs) or the
[Helm chart](https://mlamoure.github.io/purser/how-to/kubernetes-helm/) for
Kubernetes. Either way you finish in Purser's setup page in your browser, where
you create your account and save your encryption key.

### Native apps

- **[Purser for Linux](https://mlamoure.github.io/purser/how-to/clients/#install-purser-for-linux)**
  ([download](https://github.com/mlamoure/purser-desktop-linux/releases),
  [source](https://github.com/mlamoure/purser-desktop-linux))
- **[Purser for Mac](https://mlamoure.github.io/purser/how-to/clients/#install-purser-for-mac)**
  ([download](https://github.com/mlamoure/purser-desktop-mac/releases))
- Purser for Windows, coming soon
- Purser for iPhone and iPad, coming soon

## Your records stay yours

- **Your bank connection stays with you.** Purser syncs with your banks from
  your server. No AI provider is given access to your accounts.
- **No cloud account.** Purser and its database run on your machine.
- **Permissions you set.** Each agent has its own token: read only, or read
  and write.
- **Only what the question needs.** An agent can ask Purser to leave out names
  and amounts it doesn't need. Totals stay exact.
- **An audit log** of what each agent was given and what it changed.

More: [Privacy and agents](https://mlamoure.github.io/purser/explanation/privacy-and-agents/),
[Security model](https://mlamoure.github.io/purser/explanation/security/),
[Encryption at rest](https://mlamoure.github.io/purser/explanation/encryption-at-rest/).

## Is Purser for you?

Purser is for people who want to keep their financial data private, with the
option of asking an AI about it. It is also a good fit if you are leaving
Quicken or a spreadsheet and want your history to come along.

Know before you install: there is no hosted version. On a phone, use Purser in
the web browser; mobile apps are coming soon. Bank sync is optional and runs through a supported provider:
SimpleFIN Bridge today, with Plaid coming soon. These are separate services
with their own fees and bank coverage: see
[Bank sync providers](https://mlamoure.github.io/purser/how-to/bank-sync-providers/).

## Contributing

Pull requests, bug reports and ideas are all welcome.

Purser is developed in a private repository and published here one release at
a time, so a pull request isn't merged with GitHub's button. It is reviewed,
applied there, and closed here when the release that carries it is out. The
release notes credit you.

By opening a pull request you agree that:

- the contribution is your own work, or you have the right to submit it;
- you keep its copyright, and it is licensed under Purser's licence, the
  [PolyForm Noncommercial License 1.0.0](LICENSE);
- Mike Lamoureux may also license it on other terms as part of Purser, for
  example to give someone permission for commercial use.

## Help and licence

Everything is documented at
[mlamoure.github.io/purser](https://mlamoure.github.io/purser/). For questions
and help, join the [Purser Discord](https://discord.gg/4YnFWRaSvq), where new
releases are announced too. Bugs and ideas are welcome in
[Issues](https://github.com/mlamoure/purser/issues); report security problems
privately through the [Security tab](https://github.com/mlamoure/purser/security)
([security policy](.github/SECURITY.md)).

If you find Purser useful, you can
[support its development on GitHub](https://github.com/sponsors/mlamoure).
Contributions are optional and help offset the cost of the AI tools I use to
develop Purser.

Purser is free to self-host for personal and household finances under the
[PolyForm Noncommercial License 1.0.0](LICENSE), from v2026.12.2; earlier
releases remain under AGPL-3.0-only. Commercial use needs separate permission.
Third-party components and their licences are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Required Notice: Copyright (c) 2026 Mike Lamoureux
