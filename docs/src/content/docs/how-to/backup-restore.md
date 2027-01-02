---
title: Backup and restore
description: Back up the single Postgres database, keep the encryption key safe separately, rotate keys, and run a restore drill.
---

Purser keeps everything — ledger, append-only raw archive, config, audit — in
**one PostgreSQL database**. Backup and restore are therefore ordinary Postgres
operations, with one rule that matters more than any other.

## The one rule: the key is not in the backup

Data at rest is encrypted, and `PURSER_ENCRYPTION_KEY` is **not** stored in the
database. A database dump contains ciphertext and the wrapped data-encryption
keys, but not the master key that unwraps them. **A backup is useless without
the key.** Record the key separately — a password manager, not the same bucket
as your dumps — or your archived bank history is unrecoverable. This is the same
key the setup wizard reveals at install (or **Settings -> Security**, if setup was
interrupted), until you acknowledge that you have recorded it. If Purser reads
the key from a file (`PURSER_ENCRYPTION_KEY_FILE`), that file is not a record
of the key either: keep it out of any backup that holds your dumps.

## Back up

```bash
umask 077   # the dump is readable by you alone
pg_dump --format=custom --file=purser-2026-07-17.dump \
  "postgresql://purser@db.example.com:5432/purser"
```

Amounts, dates and account names are plaintext in a dump (see below), so keep
dumps private: `umask 077` before writing one, and a private bucket for copies.

That single dump is the whole instance. Store the encryption key alongside your
records of *where* the dumps live — never inside them.

## What is and is not encrypted

A dump holds ciphertext for the archived bank data, bank-feed credentials (SimpleFIN access URLs),
secrets and descriptive text (payees, descriptions, memos, notes, audit
detail), and plaintext for amounts, dates, statuses, account names, category
paths and ids. Encrypting the database files and the disks that hold your
dumps is outside Purser's control. See
[Encryption at rest](../../explanation/encryption-at-rest/) for the complete
list and what a dump reveals.

## Rotate the encryption key

Rotate with the guarded CLI. Run with **both** keys configured — the new one
first — so ciphertext re-wraps under the new key without ever exposing
plaintext, and blind indexes and content hashes stay byte-identical.

1. Set `PURSER_ENCRYPTION_KEY="<new-key>,<old-key>"` and **restart every
   Purser process** (`serve`, and `worker` if you run one) so each holds both
   keys. Stopping Purser for the rotation works as well. Restart them close
   together: a process already restarted writes under the new key, and one
   not yet restarted cannot read that, so its webhook and event deliveries
   wait. They wait for up to 24 hours and then give up the events they could
   not read, so finish this step within the day.
2. Run the rotation with the same value:

   ```bash
   export PURSER_ENCRYPTION_KEY="<new-key>,<old-key>"
   purser admin rotate-key
   ```

3. Check that Purser works, then set `PURSER_ENCRYPTION_KEY="<new-key>"` and
   restart every process again.

Do not skip step 1. The rotation commits in one step, and a process still
running with only the old key can read nothing afterwards: its scheduled
jobs (sync, matching, webhook and event delivery) fail until you restart it
with the new key. Nothing is lost if that happens. Agents' event
subscriptions are held, not ended, and deliveries resume after the restart;
see [events that cannot be read](../../reference/events-webhooks/#events-that-cannot-be-read).
See [`purser admin rotate-key`](../../reference/cli/#purser-admin-rotate-key) for detail.

With the key in a file (`PURSER_ENCRYPTION_KEY_FILE`), the file takes the
place of the variable. With Docker Compose:

1. Write both keys into the file, on one line, new key first:
   `<new-key>,<old-key>` (use `sudo` to edit it if it is owned by UID 999).
2. Stop Purser (and the `worker`, if you run `docker-compose.split.yml`) and
   run the command in a one-off container, which gets the same file:

   ```bash
   docker compose stop purser
   docker compose run --rm purser admin rotate-key
   ```

3. Write the new key alone into the file, then start Purser with
   `docker compose up -d`.

Purser reads the file only when a process starts, so a running Purser does not
see an edit until it restarts.

## Restore drill

Practice this before you need it:

1. Provision an empty PostgreSQL 16 database.
2. Before restoring into a fresh cluster, create the database owner/login used
   by the application and the read-model role: `CREATE ROLE purser_read NOLOGIN;`.
   A database dump does not include cluster roles. If this role already exists,
   preserve it. Restore any separately managed reporting login configuration
   from your secure operational records; do not enable a new login by default.
3. `pg_restore --exit-on-error --dbname=... purser-2026-07-17.dump`.
4. Start Purser with the **same** key, in `PURSER_ENCRYPTION_KEY` or in the
   file `PURSER_ENCRYPTION_KEY_FILE` names (`PURSER_DATABASE_URL` pointing at
   the restored database). For a drill beside your live instance, also set
   `PURSER_INERT=true` (see
   [Test a restore without touching your bank](#test-a-restore-without-touching-your-bank)).

At startup Purser checks an `encryption_canary` row that binds the key to the
database: a wrong or missing key **fails closed** before serving anything, naming
both fingerprints. A clean `GET /healthz` (`"status": "ok"`, `"database": "ok"`)
confirms startup and database connectivity, not the completeness of a restore.
Compare account balances and historical totals with the original instance,
open encrypted descriptions, check record counts and raw archives, and verify
that importing the same data again creates no duplicates. Do not treat health
alone as proof that your financial data has been recovered.

## Test a restore without touching your bank

A restored database started with the same key is a second live Purser: it
holds your bank connections, provider keys and webhooks, and its scheduler
would sync your banks, fetch prices, call the AI provider and deliver events
beside the original. To test a backup, or to rehearse a large import or an
upgrade on a copy, start the copy inert:

1. Restore the database as in the drill above.
2. Start the copy with the same key and `PURSER_INERT=true`, on its own
   database (`PURSER_DATABASE_URL`) and its own port or host.
3. **Right away**, check that it started inert: the start log has the line
   `purser started inert` (a separate `purser worker` logs
   `purser worker started inert`), and `GET /healthz` answers
   `"inert": true`. A
   mistyped variable name (say `PURSER_INNERT`) is ignored and starts a live
   copy, whose first bank sync runs about a minute after start; stop it at
   once if the line is missing. (A mistyped value, such as `ture`, stops the
   start with an error.)
4. Sign in. Every page shows **This copy is inert: no bank syncs and no
   outbound calls**.

On an inert copy:

- **Off:** every scheduled job (`serve` starts no scheduler, and `purser
  worker` stays up idle), and every outbound call: bank syncs and new
  connections, price fetches and the price key test, the AI provider (asking
  it, testing it), the webhook test and manual webhook delivery, and agents' event
  callbacks. Asking for one answers `409` with code `inert` (an agent's event
  callback over MCP answers error `-32026` with the same words), and nothing
  is written or marked failed: no failed price, no counted test, and the
  delivery queue restored from the backup stays exactly as it was. Ending an
  agent's event subscription works and notifies no receiver.
- Manual categorization runs its rules and payee memory for every row and
  skips the AI step, as when no AI provider is set.
- **No HTTPS port.** The copy serves no HTTPS for the native Purser apps, so
  a paired app cannot reach it by mistake. Keep in mind that a restored copy
  holds the same certificate authority, with its private key (encrypted with
  the same key), as the original: an app paired with the original would trust
  it. Keep backups as safe as the instance.
- **Works:** the web app, the API, every read, and hand edits: transactions,
  categories, rules, reconciliations, file imports and settings, so you can
  check the copy or rehearse a change on it. Events your edits produce are
  recorded and never delivered.
- **Kept:** the OIDC sign-in, the one outbound call an inert copy makes, so
  you can sign in with your identity provider; it changes nothing outside
  Purser.

When you are done, stop the copy and drop its database. Starting it without
`PURSER_INERT` makes it a second live instance; do that only if it is to
replace the original. It then delivers the events your edits on the copy
recorded and the event deliveries the backup was holding; admin webhook
deliveries older than 24 hours are given up, so only a recent backup's go
out.

## Upgrade and roll back

[Upgrade Purser](../upgrade/) is the standard procedure for every release, from
the backup to the desktop apps; this section has the detail behind it.

Upgrades move the database schema forward, and there is no downgrade. Your
rollback point is a backup taken **before** the upgrade, together with the
image you were running and the same key.

If you run a version older than 2026.12.1, upgrade to 2026.12.9 and start it
once before you upgrade further. Later versions no longer convert split lines
matched to bank transactions before 2026.12.1: they stay matched and the money
still counts once, but the bank transaction stays folded into the split
instead of having its own row in the account.

1. Note the image you run now (the exact tag or digest), and keep your key.
2. Take a backup (see [Back up](#back-up)) and check it restores, ideally into a
   scratch database.
3. Change the image to the new version and restart. With Docker Compose,
   download the new release's `docker-compose.yml` (its URL carries the
   release tag, as in the [Quickstart](../../tutorials/quickstart/)) over the
   old one in the same directory, keeping `.env`, then run
   `docker compose pull` and `docker compose up -d`. Migrations run
   automatically at startup. The API (`serve`) and the `worker` may start at the
   same time: they take turns on a database lock, so the migration runs once.
4. Check the instance as in the restore drill: balances, historical totals and
   encrypted descriptions match what you saw before.

To roll back, restore the pre-upgrade backup into a **fresh** database (the
upgraded one has the newer schema) and start the image you noted, with the same
key. Anything written after that backup is lost, so schedule upgrades when no
import or agent work is running, and take the backup immediately before.

A rollback also undoes [disabling a user](../../how-to/disable-a-user/):
someone you disabled after the backup can sign in again and their API tokens
work again. Disable them once more after you roll back.

Agent tokens carry over an upgrade. A token issued with a scope that a newer
version retired is converted to its replacement during the upgrade, keeps
working, and the conversion is recorded in the audit log.

See also [Configuration](../../reference/configuration/) for the key.
