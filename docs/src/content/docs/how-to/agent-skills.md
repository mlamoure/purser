---
title: Give your agent Purser's skills
description: Purser's step-by-step how-tos for agents, served by your instance over MCP or installed as a skill folder, and what each one covers.
---

Purser's tools say what each call does. Its **skills** say how to do a whole
job with them: a weekly review, a budget, a bill email, a brokerage statement.
A skill is a short instruction document in the
[Agent Skills](https://agentskills.io/specification) format. Your agent's
model reads it and follows it with Purser's tools; Purser serves the text and
runs no AI for it. Your agent loads a skill only when a task needs it, so the
how-tos cost nothing in a conversation that does not use them.

## The skills

| Skill | What it covers |
| --- | --- |
| `purser-ui` | Receive questions and change requests from the Purser UI, claim them, report progress, answer, and read the change record for individual undo paths |
| `weekly-review` | What changed since the last check-in (`whats_new`), then what needs your attention (`needs_attention`): problems such as late bills first, then what is yours to decide, decided one at a time, with recommendations offered as optional |
| `watch-for-events` | "Tell me when X happens": picking the event and its filters, a payment from one payer although events carry no payee, how the event reaches the agent (an automation, a scheduled poll, an admin webhook), allowing a callback address, ending a one-time watch. See [Have your agent watch for events](../watch-for-events/) |
| `budgets` | Set a budget up from your own history (`suggest_budget`, `save_budget`), check in on the month or the year (`budget_status`), what-if scenarios, over-budget alerts. See [Set and track a budget](../budgets/) |
| `bills-and-card-statements` | Bill emails, bills that vary on purpose (confirm within a tolerance), card statement emails, low-balance warnings |
| `brokerage-holdings` | Reading holdings, pricing a fund the feed sends with no value, marking buy and sell rows, and holdings entered in Purser: positions, purchases, sales, stock splits, tax lots, equity awards |
| `hand-valued-assets` | A house or a car: value changes, setting a value from an appraisal, money put in, linked loans, a sale or write-off |
| `splits-and-paychecks` | Splitting a paycheck or a mixed purchase, matching an account line to that account's bank row, merging one row with several paychecks' lines, "split like last time" |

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
`~/.claude/skills/purser/` for Claude Code. The folder changes with Purser, so
copy it again when you upgrade; the copy your Purser serves never goes out of
date.

## Which to use

Use both if your agent loads skills from disk: the folder gets a new agent
from nothing to a connected Purser, and once connected, the served copy is
current. When the two differ, the served copy matches your instance.
