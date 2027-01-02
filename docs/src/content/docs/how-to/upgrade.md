---
title: Upgrade Purser
description: The standard steps for every release - back up, upgrade the server, then the desktop apps - with how to roll back and which versions you cannot skip.
---

These are the steps for every release. Upgrade in this order: a backup, the
server, then the desktop apps.

**There is no downgrade.** An upgrade changes the database, and an older Purser
cannot use it afterwards. The backup you take first is your only way back.

The web app's sidebar shows the version you run. When a newer release is out,
administrators also see a link to its notes there.

## Before you start

- **Check whether you can skip versions.** From a version older than 2026.12.1
  you need one stop on the way: see [Skip versions](#skip-versions).
- **Read the release's notes** on
  [GitHub](https://github.com/mlamoure/purser/releases), under **Upgrade
  Considerations**.
- **Pick a quiet moment,** when no import is running and no agent is working. If
  you roll back later, everything written after the backup is lost.

## 1. Back up

1. Note the version you run now, and keep its `docker-compose.yml` or chart.
2. Take a backup immediately before you upgrade:
   [with Docker Compose](../docker-compose/#data-and-the-named-volume), or
   [with any other PostgreSQL](../backup-restore/#back-up).
3. Check that you have your encryption key. It is not in the backup, and the
   backup is useless without it.

Ideally, check that the backup restores, with the
[restore drill](../backup-restore/#restore-drill).

## 2. Upgrade the server

Follow the steps for the way you run Purser:

- [Docker Compose](../docker-compose/#upgrade)
- [Kubernetes with the Helm chart](../kubernetes-helm/#upgrade)

Purser updates its database by itself when the new version starts. Your agents'
tokens carry over.

Then open Purser and check that your balances and older totals match what you
saw before.

If you installed Purser's skill folder for an agent, copy it again from the new
release: see [Give your agent Purser's skills](../agent-skills/#way-2-install-the-skill-folder).
The web app comes with the server, so there is nothing else to update for it.

## 3. Update the desktop apps

Update Purser for Linux and Purser for Mac after the server:
[Update a desktop app](../clients/#update-a-desktop-app) has the steps.

The order matters because of which versions work together:

- A server accepts apps of its own version and of the release before it. So an
  app you have not updated yet keeps working after one server upgrade, and no
  longer than that.
- An app that is newer than the server cannot connect to it.

## Skip versions

You can go straight to the newest version. When it starts, it makes every
database change your version has not had yet, in order. The exceptions are
listed here:

| If you run | Do this first |
| --- | --- |
| A version older than 2026.12.1 | Upgrade to 2026.12.9 and start it once. Then upgrade to the newest version. |

If you skip that stop, your money still counts once, but bank transactions
matched to split lines before 2026.12.1 get no row of their own in the account.
[Upgrade and roll back](../backup-restore/#upgrade-and-roll-back) explains it.

## Roll back

To return to the version you had, you need the backup from step 1, that
version's image and the same encryption key.

1. Stop Purser.
2. Restore the backup into a **fresh** database, as in the
   [restore drill](../backup-restore/#restore-drill). The upgraded database
   cannot be used.
3. Start the version you noted, with the same key, on that database.
4. If you already updated a desktop app, install its earlier version again: the
   newer app cannot connect to the older server.

Rolling back returns everything to the moment of the backup:

- Everything written after it is gone: transactions, edits, imports and
  settings.
- A user you disabled after the backup can sign in again, and their API tokens
  work again. [Disable them](../disable-a-user/) once more.

## What a release's notes add

These steps are the same for every release. A release's notes list only what
differs for that release, under **Upgrade Considerations**.
