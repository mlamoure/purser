---
title: Quickstart
description: Start the server, set up your accounts and choose a Purser app.
---

You'll start Purser with Docker Compose and finish setup in your browser.
If you'd like your AI agent to handle the installation, send it
[Set up Purser with your AI](../ai-setup/).

Before you begin, install Docker with Compose and curl on a Linux machine
(amd64 or arm64) or an Apple silicon Mac. Our [Docker on macOS
guide](../../how-to/macos-uvx/) includes an installation script. Compose
downloads a ready-to-run image.

Bank sync is optional. For live bank data, have your
[SimpleFIN Bridge](https://bridge.simplefin.org/) setup token handy.

## 1. Download the compose file and generate the encryption key

```bash
mkdir purser && cd purser
curl -fsSLO https://raw.githubusercontent.com/mlamoure/purser/v2027.1.1/docker-compose.yml
docker compose pull
docker run --rm ghcr.io/mlamoure/purser:v2027.1.1 keygen
```

The compose file belongs to the latest release, 2027.1.1, and names its image,
`ghcr.io/mlamoure/purser:v2027.1.1` (linux/amd64 and linux/arm64). Every
release publishes its own at the same address under its tag (`vYYYY.M.PATCH`).
The last command generates a key without starting the app or connecting
to the database.

Record the generated key in a password manager, separately from your backups.
Encrypted data, including the archived bank history, is unrecoverable without it.

## 2. Start the application

```bash
export PURSER_ENCRYPTION_KEY="YOUR_KEY"
docker compose up -d
curl http://localhost:8000/healthz
```

Instead of exporting the key in every shell, you can put the line
`PURSER_ENCRYPTION_KEY=` followed by the key in a `.env` file next to
`docker-compose.yml` (readable only by you); Compose reads it automatically.

Expected: an answer that starts `{"status":"ok","database":"ok"` (the rest names the build). Two containers run: the app and
PostgreSQL 16. Migrations apply automatically on startup. Purser refuses to
start without the key: Compose still starts the containers, but `purser` keeps
restarting and `docker compose logs purser` says the key is not set. If another
program already uses port 8000, add `PURSER_HOST_PORT=8010` to `.env` and use
that port below. Compose publishes Purser on this machine only; to use it from
another machine at home, see
[Another machine on your home network](../../how-to/docker-compose/#another-machine-on-your-home-network),
or [Use Purser over Tailscale](../../how-to/tailscale/) for your own devices at home and away.

## 3. Run the setup wizard

Open `http://localhost:8000`. The first-run wizard walks you through
everything else:

1. Create the admin account. The page asks for a **setup code** first, which
   Purser printed to its log when it started:

   ```bash
   docker compose logs purser | grep setup_code
   ```

   Enter the 16 letters and digits after `setup_code` (capitals and hyphens do
   not matter). The code is there because the setup page is open to anyone who
   can reach the address until the admin exists; only someone who can read the
   log can finish it. It stops working once the admin account is created.
2. Confirm the encryption key: the wizard shows the key Purser is running with
   until you acknowledge it. Check that it matches the key you stored, then
   acknowledge it.
3. (Optional) Paste a SimpleFIN **setup token** to connect your bank.
4. Map the discovered accounts, when you connected a bank in step 3: Purser
   proposes a type for each from the bank's name, and starts each account
   from the balance your bank reports.
5. (Optional) Import history from a Quicken for Mac data file, a QIF file or
   a bank's CSV export: the same flow as the **Import** page, where you can
   also do it later.
6. Connect your AI agent: the wizard creates a scoped **read + write** API
   token and shows the exact steps for your client, with the address and
   token filled in: Claude Code, Claude Desktop, Codex, Gemini,
   [OpenClaw](../../how-to/connect-openclaw/) or any other MCP client. For
   [Meta Muse](../../how-to/connect-muse/) it shows a message to send, without
   the token. That scope pair lets your agent act for you: you can review its
   changes in the audit log.

SimpleFIN setup tokens come from your SimpleFIN Bridge account page and are
one-time secrets — paste them only into the wizard, never into a chat.
If the first fetch fails or times out after the token is claimed, keep the
wizard open and select **Connect & fetch** again. It retries the saved
connection without claiming the token twice. You can also skip the feed and
finish setup; errors appear as announcements for assistive technology.

If you reload or close the page after creating the admin, sign in instead: the
wizard does not come back, but the Overview shows a **Finish setting up** card
listing what is still open (recording the encryption key, connecting a feed,
mapping its accounts, connecting an agent), each with the reason and a link to
where it gets done. The card disappears once everything is done, or when you
dismiss it. A bank account that arrives after setup is not part of this card:
the Overview lists it separately until you map or ignore it.

## 4. Choose your app

We recommend [Purser for Linux](../../how-to/clients/#install-purser-for-linux)
or [Purser for Mac](../../how-to/clients/#install-purser-for-mac). The guide
walks you through installing the app and connecting it to your server.

Prefer a browser? Bookmark the address you used in step 3. The full web
app is included with Purser.

## Balances match your bank from the start

A bank feed delivers about three months of transactions and no balance from
before them. With **Start from the bank's balance** ticked in the map form
(the default for a new account), Purser adds one starting entry per account,
so balances and net worth match your bank as soon as the accounts are mapped.
Import older history whenever you like: Purser lowers the starting entry by
what the file brings in. See
[Start an account from the bank's balance](../../how-to/starting-balance/).

## Build from source

To run code from the repository instead of the published image, clone it and
build (this needs Git), then continue with the key and step 2 in the clone:

```bash
git clone https://github.com/mlamoure/purser.git
cd purser
docker compose build purser
```

The local build takes the image name from the compose file and stands in for
that release's published image until `docker compose pull purser`.

## Where next

- [Connect an agent](../../how-to/connect-an-agent/) — client setup and connection check.
- [Explore Purser's built-in skills](../../how-to/agent-skills/). For a first
  [weekly review](../../skills/weekly-review/), ask your agent “What changed
  this week? Show me anything that needs my attention.”
- [Run with Docker Compose](../../how-to/docker-compose/) — `.env`, the database password, upgrades and the worker split.
- [Put Purser behind a reverse proxy](../../how-to/reverse-proxy/) — HTTPS for remote access.
- [Configuration](../../reference/configuration/) — every `PURSER_*` variable.
- [Backup and restore](../../how-to/backup-restore/) — set this up before you rely on your records.
- [The ledger](../../explanation/ledger/) — balanced postings, source records and correction history.
