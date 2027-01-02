---
title: Give your agent Purser's skills
description: Purser's step-by-step how-tos for agents, served by your instance over MCP or installed as a skill folder, and what each one covers.
---

Purser's **built-in skills** guide your agent through tasks that take
several steps. When the bank only says “Amazon”, for example, your agent
can check your orders and propose categories for the items you bought.

A skill is a short instruction document in the
[Agent Skills](https://agentskills.io/specification) format. Your agent's
model reads it and follows it with Purser's tools; Purser serves the text and
runs no AI for it. Your agent loads a skill only when a task needs it, so the
how-tos cost nothing in a conversation that does not use them.

See [how agents work with Purser](../../explanation/agents-and-purser/) for what your client can do with these skills.

## Choose a skill

Pick a task for sample prompts, an example conversation and what your agent
can change. For a first purchase review, try the
[Amazon walkthrough](../amazon-orders/).

| Skill | What you can ask your agent to do |
| --- | --- |
| [Orders and receipts](../../skills/orders-and-receipts/) | Categorize Amazon purchases, split mixed charges and trace refunds. |
| [Budgets](../../skills/budgets/) | Create a budget from past spending and adjust your targets. |
| [Weekly review](../../skills/weekly-review/) | Check what changed and decide what needs attention. |
| [Bills and card statements](../../skills/bills-and-card-statements/) | Update a payment from a statement and check the next due date. |
| [Splits and paychecks](../../skills/splits-and-paychecks/) | Divide a payment among categories or enter deductions from a pay stub. |
| [Brokerage holdings](../../skills/brokerage-holdings/) | Check investments, record trades and review tax lots. |
| [Hand-valued assets](../../skills/hand-valued-assets/) | Update a valuation and see how a loan affects equity. |
| [Watching for events](../../skills/watch-for-events/) | Ask for a notification when a payment arrives or a balance runs low. |
| [Working from inside Purser](../../skills/purser-ui/) | Send your agent a question about the page you are viewing. |

What every session needs whatever the task (write or propose, privacy per
call, amounts as decimal strings, never adding rows up yourself, the bank
sync limit) is not a skill: your agent always has it from the server's
instructions and from `describe`.

## Way 1: from your Purser, over MCP

Your Purser serves the skills itself, so they always match its version and
there is nothing to install or update.

- **Clients that support the MCP Skills extension** (`io.modelcontextprotocol/skills`)
  discover the skills when they connect and load one when it is needed. Your
  agent sees the names and descriptions; the text arrives only when it picks a
  skill. Nothing to configure beyond [connecting the agent](../connect-an-agent/).
- **Every other client** gets the same text from the `read_skill(name)` tool.
  `describe`, the first call of every session, lists the skills with a
  description of when each applies, and `GET /llms.txt` lists them too.

A skill's text is served to authenticated callers only, like everything under
`/mcp` (`/llms.txt` needs no token and lists only the names and descriptions).
The skills are static text and carry no account data.

## Way 2: install the skill folder

The `skills/purser/` folder in the
[source repository](https://github.com/mlamoure/purser) is an installable
skill for agents that load skills from disk (Claude Code, OpenClaw and
others). Its `SKILL.md` also covers what an agent needs before any server
exists: installing Purser, the steps only you can do, and connecting. The
topic how-tos sit beside it as one file each (`budgets.md`,
`weekly-review.md`, ...), the same text your Purser serves.

Copy the folder from the release you run (the tag `vYYYY.M.PATCH` that your
`docker-compose.yml` names) into your agent's skills directory, for example
`~/.claude/skills/purser/` for Claude Code. OpenClaw has a command for it: see
[Connect OpenClaw](../connect-openclaw/#install-the-purser-skill). The folder
changes with Purser, so copy it again when you upgrade; the copy your Purser
serves never goes out of date.

## Which to use

Use both if your agent loads skills from disk: the folder gets a new agent
from nothing to a connected Purser, and once connected, the served copy is
current. When the two differ, the served copy matches your instance.
