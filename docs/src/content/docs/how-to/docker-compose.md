---
title: Run with Docker Compose
description: What the bundled compose files run, the .env file, the database password, the first run and its setup code, using Purser from another machine at home, the API and worker split, data, health checks and upgrades.
---

Docker Compose is one of the two supported ways to run Purser; the other is
Kubernetes with the [Helm chart](../kubernetes-helm/). The
[Quickstart](../../tutorials/quickstart/) takes you from an empty directory to
a running instance with Compose; this page explains what the compose files do
and how to run them from then on.

## What docker-compose.yml runs

`docker-compose.yml` starts two containers on a private Compose network:

| Service | What it does |
| --- | --- |
| `purser` | The published image for one release (`ghcr.io/mlamoure/purser:v<version>`, linux/amd64 and linux/arm64). Its default command, `purser serve`, applies database migrations, starts the scheduled jobs (bank sync, matching and the other daily jobs) in the same process, then serves the web UI, the REST API and `/mcp` on port 8000, and the same API over HTTPS on port 8443 for the native Purser apps (see [HTTPS for the Purser apps](#https-for-the-purser-apps)). It runs with every Linux capability dropped and `no-new-privileges`, and restarts unless you stop it. |
| `postgres` | PostgreSQL 16. Its data lives in the named volume `purser-pgdata`. It is not published on any host port: only containers on the Compose network reach it. |

`purser` waits until `postgres` reports healthy before it starts. Purser keeps
everything in that one database, so the volume is the whole instance, together
with the encryption key, which is never stored in it.

## The .env file

Compose reads a file named `.env` in the same directory as
`docker-compose.yml` and substitutes its values into the compose file. Keep it
readable only by you (`chmod 600 .env`): it holds the encryption key.

```bash
PURSER_ENCRYPTION_KEY=YOUR_KEY
POSTGRES_PASSWORD=YOUR_DATABASE_PASSWORD
PURSER_TIMEZONE=America/New_York
```

| Variable | Default | Used for |
| --- | --- | --- |
| `PURSER_ENCRYPTION_KEY` | none | Required, unless you keep the key in a file. Without a key, `docker compose up -d` still starts the containers, but Purser stops at startup with an `error:` line in `docker compose logs purser` and its container restarts until a key is set. See [Encryption at rest](../../explanation/encryption-at-rest/). |
| `PURSER_ENCRYPTION_KEY_FILE` | none | The path, inside the container, of a file holding the key, instead of `PURSER_ENCRYPTION_KEY`. See [Keep the encryption key in a file](#keep-the-encryption-key-in-a-file). |
| `POSTGRES_PASSWORD` | `purser` | The database password, given to both containers. See [Set the database password](#set-the-database-password). |
| `PURSER_TIMEZONE` | `UTC` | The household's time zone, an IANA name. **Settings**, **General** overrides it later. |
| `PURSER_HOST_PORT` | `8000` | The port on the Docker host. Change it when another program already uses 8000. A Compose setting only. |
| `PURSER_HTTPS_HOST_PORT` | `8443` | The Docker host's port for HTTPS, which the native Purser apps connect to. Change it when another program already uses 8443. Compose passes it to Purser, which puts it in the "Connect a device" link. |
| `PURSER_BIND_ADDRESS` | `127.0.0.1` | The host interface both published ports listen on. Compose passes it to Purser too, which shows how it is reached under **Settings**, **General**. |
| `PURSER_PUBLIC_URL` | `http://localhost:8000` (with your `PURSER_HOST_PORT`) | The address people and agents use to reach Purser. |
| `PURSER_ALLOWED_HOSTS` | none | The machine's other names on the home network, exact and comma-separated. See [Another machine on your home network](#another-machine-on-your-home-network). |

The `.env` file only fills in the compose file. `docker-compose.yml` passes the
`purser` container its database URL, the encryption key (`PURSER_ENCRYPTION_KEY`
or `PURSER_ENCRYPTION_KEY_FILE`), `PURSER_PUBLIC_URL`, `PURSER_ALLOWED_HOSTS`,
`PURSER_BIND_ADDRESS`, `PURSER_HTTPS_HOST_PORT` and `PURSER_TIMEZONE`, and nothing else, so another line
in `.env` (for example `PURSER_LOG_LEVEL`) does not reach Purser. Set other variables in an override
file (below), or set the [runtime-editable ones](../../reference/configuration/#runtime-editable)
in the Purser UI under **Settings**.

## Keep your changes in an override file

Compose also reads `docker-compose.override.yml` from the same directory and
merges it over `docker-compose.yml`. Put your own changes there rather than in
`docker-compose.yml`, so that an upgrade can replace the release's file without
losing them:

```yaml
# docker-compose.override.yml
services:
  purser:
    environment:
      PURSER_LOG_LEVEL: DEBUG
```

Run `docker compose config` to see the merged result before you start it.

## Set the database password

The bundled database password defaults to `purser`. The database is reachable
only from the Compose network, but change the default anyway, and do it
**before the first `docker compose up`**: the PostgreSQL image sets the
password only when it initialises an empty volume. Put a long random value of
letters and digits in `.env` (the password is placed in a database URL, where
characters such as `@`, `:`, `/` or `#` would break it):

```bash
echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" >> .env
```

Once the volume exists, changing `POSTGRES_PASSWORD` in `.env` alone does not
change the database's password. Purser then fails to start, and its log shows
`password authentication failed for user "purser"`. To change it later, change
it inside PostgreSQL first, then in `.env`:

```bash
docker compose exec postgres psql -U purser -d purser
```

At the `purser=#` prompt, run `\password purser`, enter the new password twice,
then `\q`. Put the same password in `.env` as `POSTGRES_PASSWORD` and run
`docker compose up -d`, which recreates both containers with the new value.

## The first run and the setup code

A new Purser has no accounts, so its first page is the setup wizard, and the
wizard's first step creates the admin account. Until that account exists the
page is open to anyone who can reach Purser's address, so creating the admin
needs a **setup code** that only someone with access to the Docker host has.
Purser prints it to its log every time it starts while no account exists:

```bash
docker compose logs purser | grep setup_code
```

The line looks like this, and the code is the value of `setup_code`:

```text
purser-1  | {"setup_code": "XXXX-XXXX-XXXX-XXXX", "event": "first-run setup code: enter it in the setup wizard to create the administrator", "level": "info", "timestamp": "2026-01-05T12:00:00Z"}
```

- The code is the same at every start until the admin exists, so restarting or
  recreating the container (for example after editing `.env`) does not change
  it. Any of the lines is the right one.
- Capitals and hyphens do not matter when you type it. After five wrong codes
  from one address Purser makes that address wait, 30 seconds at first and at
  most 15 minutes. The address is the one Purser sees, which can be shared: a
  page open in your own browser, or, where Docker shows every device as one
  address (Docker Desktop and Colima on a Mac), any device on your network.
  Such a guesser cannot complete setup, but while it keeps guessing you are
  kept waiting too. Close the browser tabs you do not need, or take Purser off
  the network again (remove `PURSER_BIND_ADDRESS` from `.env`, then
  `docker compose up -d`); `docker compose restart purser` ends the wait at
  once.
- It is printed whatever `PURSER_LOG_LEVEL` is, and by the container that
  serves the web UI (`purser`), not by a separate `worker`.
- It stops working when the admin account is created, and the line is not
  printed again. It is not the encryption key and unlocks nothing afterwards.

### If someone else created the admin first

If a new installation shows a sign-in form although you never created the
admin, someone else completed setup. That took the setup code, so it was
someone who can read the log or was given the code. They hold the admin
account and were shown the encryption key, so the installation cannot be kept,
and while it holds nothing of yours it can be replaced.

Be sure first. Did you, or anyone you gave the setup code to, create an
account on this Purser, at any time? **A forgotten password is not this
case**, and what follows is not the fix for it: it deletes every record, and
your records are intact. For a forgotten password, run
`docker compose exec purser purser reset-password you@example.com` and follow
[Forgot your password](../forgot-password/). Then look at what the installation holds, in the
directory with `docker-compose.yml`. This command only reads:

```bash
grep -q 'image: ghcr.io/mlamoure/purser:' docker-compose.yml && docker compose exec -T postgres psql -U purser -d purser -At -F ' ' -c "SELECT 'accounts', (SELECT count(*) FROM accounts WHERE NOT is_virtual), 'transactions', (SELECT count(*) FROM transactions), 'bank_connections', (SELECT count(*) FROM connections), 'admin_created_minutes_ago', (SELECT floor(extract(epoch FROM now() - min(created_at)) / 60)::int FROM users)"
```

It prints, for example, `accounts 0 transactions 0 bank_connections 0
admin_created_minutes_ago 7`. If a count is not `0`, or the admin account is
older than the installation you just made, stop: this Purser has been used.

To replace it, run this as one command. It refuses outside the Purser
directory, refuses when the installation holds records or its admin account is
more than an hour old, and deletes only after it has saved a database dump and
a copy of `.env` outside the Purser directory:

```bash
if ! grep -q 'image: ghcr.io/mlamoure/purser:' docker-compose.yml 2>/dev/null; then
  echo "STOP: this is not the purser directory"
elif [ "$(docker compose exec -T postgres psql -U purser -d purser -At -c "SELECT (SELECT count(*) FROM accounts WHERE NOT is_virtual) + (SELECT count(*) FROM transactions) + (SELECT count(*) FROM connections) = 0 AND (SELECT now() - min(created_at) < interval '60 minutes' FROM users)")" != t ]; then
  echo "STOP: this installation holds records, or its admin account is not new"
else
  KEEP="$HOME/purser-discarded-$(date +%Y%m%d-%H%M%S)"
  (umask 077; mkdir "$KEEP" \
    && docker compose exec -T postgres pg_dump -U purser --format=custom purser > "$KEEP/purser.dump" \
    && cp .env "$KEEP/env") \
    && [ -s "$KEEP/purser.dump" ] && [ -s "$KEEP/env" ] \
    && grep -q 'image: ghcr.io/mlamoure/purser:' docker-compose.yml && docker compose down -v && rm .env \
    && echo "Deleted. The old database and key are kept in $KEEP"
fi
```

`Deleted` names the folder with the copy. Delete that folder once you are sure
nothing in it was yours; until then,
[Backup and restore](../backup-restore/) can bring the old installation back
from it (the file `env` holds its key). Then generate a new key as in the
[Quickstart](../../tutorials/quickstart/) and start again.

If you [keep the key in a file](#keep-the-encryption-key-in-a-file), the copy
of `.env` does not hold it: copy that key file into the same folder yourself,
and delete it with `.env`.

If it answers `STOP` and you are certain the installation never held your
data (for example, you noticed a day later), make the same two copies by hand
as described in [Backup and restore](../backup-restore/) before you remove
anything.

## Keep the encryption key in a file

The compose file hands Purser the key as the environment variable
`PURSER_ENCRYPTION_KEY`. A container's environment is readable by more than
the people who administer the host: `docker inspect` and `docker compose
config` print it, and so can any tool with read-only access to the Docker API
(a dashboard, a monitoring tool, an agent that lists containers). Purser can
read the key from a file instead (`PURSER_ENCRYPTION_KEY_FILE`); those
commands then show only the file's path.

The shipped compose files pass Purser both variables, so this takes an
override file and one line in `.env`, and no edit to `docker-compose.yml`. An
upgrade replaces `docker-compose.yml` as usual and leaves `.env`, the override
file and the key file as they are.

1. Move the key from `.env` into a file next to `docker-compose.yml`, without
   printing it:

   ```bash
   (umask 077; sed -n 's/^PURSER_ENCRYPTION_KEY=//p' .env > purser_encryption_key)
   ```

2. Let Purser read it. Purser runs as UID 999 inside the container, and
   Compose mounts the file with the owner and mode it has on the host, so a
   file only you can read is refused with "Permission denied". Either:
   - with root on the host (tightest):
     `sudo chown 999:999 purser_encryption_key && sudo chmod 400 purser_encryption_key`;
   - without root: keep the file yours, run `chmod 440 purser_encryption_key`,
     and give the container your group with the `group_add` line in the next
     step (your group id is what `id -g` prints).

   Never make the file readable by everyone.

3. Mount the file into the container with an
   [override file](#keep-your-changes-in-an-override-file). Create
   `docker-compose.override.yml` next to `docker-compose.yml`, or add these
   entries to the one you have:

   ```yaml
   # docker-compose.override.yml
   services:
     purser:
       secrets:
         - purser_encryption_key
       # Only for the without-root option: your group id, from `id -g`.
       # group_add: ["1000"]

   secrets:
     purser_encryption_key:
       file: ./purser_encryption_key
   ```

   Compose mounts the file read-only at `/run/secrets/purser_encryption_key`.

4. In `.env`, delete the `PURSER_ENCRYPTION_KEY=` line (Purser refuses to
   start when the key is set both ways) and add this one in its place:

   ```bash
   PURSER_ENCRYPTION_KEY_FILE=/run/secrets/purser_encryption_key
   ```

   Then run `docker compose up -d`, which recreates the container with the
   file and without the key.

`docker compose config` and `docker inspect` now show
`PURSER_ENCRYPTION_KEY_FILE=/run/secrets/purser_encryption_key`, an empty
`PURSER_ENCRYPTION_KEY` and no key. If the file is missing, empty or
unreadable, `docker compose logs purser` shows one `error:` line naming the
variable and the path, and the container restarts until you fix it. The key is
still read by anyone who administers the host (root, or a member of the
`docker` group, who can read the file or `docker exec` into the container),
and the file is not a backup: keep the key in your password manager as well,
and keep the file out of the backups that hold your database dumps.

With [the worker run separately](#run-the-worker-separately), the `worker`
reads the key too. It gets `PURSER_ENCRYPTION_KEY_FILE` from `.env` like the
`purser` container, and needs the file mounted as well. Give it the same
`secrets:` (and `group_add`) in the override file:

```yaml
services:
  purser:
    secrets:
      - purser_encryption_key
  worker:
    secrets:
      - purser_encryption_key

secrets:
  purser_encryption_key:
    file: ./purser_encryption_key
```

Then name the override file after `docker-compose.split.yml` in
`COMPOSE_FILE`, as that section shows. An override file that names `worker`
works only together with `docker-compose.split.yml`: without it, Compose stops
with `service "worker" has neither an image nor a build context specified`.

## Reach Purser from other machines

By default the published port listens on `127.0.0.1:8000`, so only the Docker
host itself can reach Purser. That is all you need when your browser and your
agent run on the same machine.

### Another machine on your home network

To use Purser from another machine at home (a laptop, while Purser runs on a
home server), let the port listen on the network, tell Purser its address and
list the other names the machine goes by. Add these lines to `.env`, with the
Docker host's own address and name, then run `docker compose up -d`:

```bash
PURSER_BIND_ADDRESS=0.0.0.0
PURSER_PUBLIC_URL=http://192.168.1.20:8000
PURSER_ALLOWED_HOSTS=192.168.1.20,homeserver,homeserver.local
```

Purser is then reached over plain HTTP at that address. This is the supported
setup for a home network you trust:

- **The first two settings are both needed.** With only
  `PURSER_BIND_ADDRESS`, the web UI opens from other machines but `/mcp`
  refuses agents with HTTP 421, because the address they used is not one
  Purser was told about.
- **Its names.** `/mcp` answers at the host in `PURSER_PUBLIC_URL`, at the
  names in `PURSER_ALLOWED_HOSTS` and at `localhost` on the Docker host, and
  refuses any other name with HTTP 421 (the answer says how to allow it). List
  each name exactly, comma-separated: wildcards are refused, because the check
  exists to stop DNS rebinding, and a malformed line stops Purser at startup
  with a log line naming the entry. Links and connection steps keep using
  `PURSER_PUBLIC_URL`. Give the machine a fixed address in your router.
- **Unencrypted for browsers and agents.** The admin password and agent
  tokens cross your home network in the clear on the HTTP port. The native
  Purser apps use the HTTPS port instead, published on the same address
  ([HTTPS for the Purser apps](#https-for-the-purser-apps)).
- **The setup page is open until the admin exists, the setup is not.** Other
  machines can open the wizard, but creating the admin needs the
  [setup code](#the-first-run-and-the-setup-code) from Purser's log. You can
  open Purser to the network before or after creating the admin.
- **A host firewall** may need the port allowed for your home network.

[Set up Purser with your AI](../../tutorials/ai-setup/#use-purser-from-another-machine-on-the-home-network)
has a command that finds the address and the names and writes the three lines.
**Settings**, **General** then says "Reachable from: your home network"
with the address agents connect to, and warns when you have the web UI open at
an address agents cannot use.

To go back to this machine only, remove the `PURSER_BIND_ADDRESS`,
`PURSER_PUBLIC_URL` and `PURSER_ALLOWED_HOSTS` lines from `.env`, then run
`docker compose up -d`.

### HTTPS for the Purser apps

[Purser for Linux and Purser for Mac](../clients/) open a browser for sign-in.
Give Purser an address with a certificate your browser and desktop trust, with
an [HTTPS reverse proxy](../reverse-proxy/) or [Tailscale](../tailscale/). The
built-in certificate described below covers the app connection alone.

The native Purser apps never use plain HTTP, whatever the network: an app
cannot tell your home network from another that hands out the same addresses.
Purser serves them HTTPS on a second port, 8443 inside the container,
published on `PURSER_BIND_ADDRESS` at `PURSER_HTTPS_HOST_PORT` (8443). The HTTP
port is unchanged, and browsers and agents keep using it.

- **Its certificate comes from Purser itself.** On its first start Purser
  creates a small certificate authority of its own and keeps its private key
  encrypted with your encryption key, like its other secrets. Each start signs
  a server certificate from it that names the addresses Purser knows:
  the host of `PURSER_PUBLIC_URL`, the names in `PURSER_ALLOWED_HOSTS`,
  `localhost` and the container's own. Purser replaces the certificate before
  it expires, and when those addresses change, with nothing for you to do.
- **Apps pair with it.** **Settings**, **Agents & API**, **Signed-in devices**,
  **Connect a device** shows a link and a QR code, and so does
  `docker compose exec purser purser admin connect-link` on the Docker host. They carry the HTTPS
  address and the fingerprint of Purser's certificate authority; the app
  trusts that authority for this Purser and nothing else, so renewals and
  address changes never need pairing again. The address in the link is
  `PURSER_PUBLIC_URL`'s host on `PURSER_HTTPS_HOST_PORT`: set up the home
  network as above and the link works from your other machines.
- **Pair on a network you trust, or check out of band.** The web page that
  shows the link comes over the plain HTTP address, so someone able to alter
  traffic on your network while you pair could swap the fingerprint. The
  host command prints the same link and fingerprint without that network:
  pair from its QR code, or compare its fingerprint with the one the app
  shows before you accept.
- **Browsers are not meant to use it.** A browser opened at the HTTPS port
  warns, because it does not know Purser's certificate authority. Keep using
  the HTTP address. There is no setting that turns certificate checks off.
- **Never trust Purser's authority system-wide.** Do not add its certificate
  to an operating system's, phone's or browser's trusted certificates. A
  trusted authority vouches for every website, and Purser's cannot be limited
  to Purser's own names, so anyone who obtained its key could then
  impersonate any site to that device. The apps trust it for Purser alone.
- **Turning it off.** `PURSER_HTTPS_PORT=0` in an override file serves HTTP
  alone; the apps then have nothing to connect to. If the port cannot be
  served (taken by another program, say), Purser logs an
  `https port not served` error naming the cause, keeps serving HTTP, and
  **Connect a device** shows the reason instead of a link.
- **With a reverse proxy.** When `PURSER_PUBLIC_URL` is an `https://` address
  (your own [reverse proxy](../reverse-proxy/) or [Tailscale](../tailscale/)), the link sends apps there
  and tells them to check its certificate the ordinary way; the HTTPS port is
  then not needed.

### Beyond your home network

Purser is not designed to face the internet by itself, and that setup is not
tested. If you want it anyway, put your own HTTPS reverse proxy in front, keep
`PURSER_BIND_ADDRESS` at `127.0.0.1` and set `PURSER_PUBLIC_URL` to the HTTPS
address; see [Put Purser behind a reverse proxy](../reverse-proxy/). Never
publish plain HTTP to the internet.

A private network of your own, such as Tailscale, keeps Purser off the
internet: only devices you let onto that network can open it.
[Use Purser over Tailscale](../tailscale/) shows how to give Purser an
`https://` address there.

`PURSER_PUBLIC_URL` must be the address people actually use: it decides whether
the session cookie is marked secure, it is the base of the single sign-on
redirect address, and the MCP endpoint refuses requests for any other host
not listed in `PURSER_ALLOWED_HOSTS` (HTTP 421, with the address to use). After changing it, run
`docker compose up -d`.

## Run the worker separately

By default one `purser` container serves requests and also runs the scheduled
jobs. `docker-compose.split.yml` moves the jobs into a second container from
the same image:

- the `purser` container gets `PURSER_DISABLE_SCHEDULER=1` and only serves
  requests;
- a new `worker` container runs `purser worker`, which runs only the scheduled
  jobs. It publishes no port and has no health check; read its state with
  `docker compose logs worker`.

Download `docker-compose.split.yml` from the same release tag as
`docker-compose.yml`, into the same directory, then name both files:

```bash
docker compose -f docker-compose.yml -f docker-compose.split.yml up -d
```

To avoid typing the file list every time, add it to `.env`:

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.split.yml:docker-compose.override.yml
```

When you name files with `-f` or `COMPOSE_FILE`, Compose no longer reads
`docker-compose.override.yml` by itself, so list it too if you have one.

Run **exactly one worker**. The jobs take no lock against each other, so a
second worker would run every scheduled job again: each bank sync, matching
run and webhook delivery pass would happen twice. Do not scale the `worker` service, and do not
run a second copy of the stack against the same database.

### Serve with several processes

This is optional: Purser runs one serve process unless you ask for more, and
one is enough for most households. One `purser serve` process runs the work of
one request at a time, so when several people, tabs or agents read at once,
their requests wait for each other. With the worker split in place, the
`purser` container can run several serve processes on the same ports. Set the
number in `.env`:

```bash
PURSER_SERVE_PROCESSES=2
```

then `docker compose up -d`. Two to four suit most machines; more than the
machine's CPU cores gains nothing.

- **Sign-in throttling is counted in each process.** With four processes a
  password guesser gets up to four times the attempts before a lockout; the
  same holds for the setup code, password-reset requests and webhook
  verification handshakes.
- `purser serve` refuses to start with more than one process unless
  `PURSER_DISABLE_SCHEDULER` is set and the worker runs the jobs, as
  `docker-compose.split.yml` does.
- Each process keeps its own copy of the search text, so memory grows with the
  number of processes and with the ledger: with 50,000 transactions each
  process used about 290 MiB, plus about 150 MiB for the process that starts
  them.
- Each process can open up to 51 database connections under load, and the
  worker about 10. `docker-compose.split.yml` raises Postgres's limit to 250
  connections, enough for four processes. For more processes, or with a
  database of your own, set `max_connections` to at least 51 for each process
  plus 13. When the limit is too low, the log says
  `database connections may run out` at start, with the numbers.
- If one process stops unexpectedly, the others stop too and the container
  restarts with all of them.

Sessions, agent tokens and the agent socket work the same whichever process
answers. A change, including a settings change, reaches the other processes'
answers and the web app's live updates as soon as its notice does, normally
within a second. The worker can take up to 30 seconds to see a settings
change, as it always could.

## Data and the named volume

The database lives in the Docker volume `purser-pgdata`, which Compose names
after the project, normally the directory name (for example
`purser_purser-pgdata`; `docker volume ls` shows it).

- `docker compose down` removes the containers and keeps the volume.
- `docker compose down -v` **deletes the volume and every record in it.**

Back up with `pg_dump` through the `postgres` container:

```bash
umask 077
docker compose exec -T postgres pg_dump -U purser --format=custom purser > purser-backup.dump
```

[Backup and restore](../backup-restore/) covers what a dump contains, the
restore drill and key rotation.

## Health checks

Both containers have health checks, and `docker compose ps` shows their state:

- `purser` requests `GET /healthz` inside the container every 30 seconds
  (after a 15 second start period) and is unhealthy after three failures. A
  healthy answer has `"status": "ok"` and `"database": "ok"`; it confirms the
  process is serving and the database answers, nothing more. It also says
  which build answers: `version`, `commit` and `built_at` (the commit the
  image was built from and when; `unknown` for an image built without them)
  and `schema_revision` (the database's migration), and `inert` (whether it
  was started with `PURSER_INERT`). Compare `commit` with the
  image you meant to deploy, or run `docker compose exec purser purser
  --version`.
- `postgres` runs `pg_isready` every 10 seconds.

Docker does not restart a container for being unhealthy; `restart:
unless-stopped` restarts it when the process exits. Purser exits at startup
when the key is missing or does not match the database, or when migrations
fail, so a container that keeps restarting means you should read
`docker compose logs purser`.

## Upgrade

These are the server's steps in [Upgrade Purser](../upgrade/), the standard
procedure for every release.

Each release publishes its own compose files under its tag. To upgrade:

1. Take a backup, and keep the image tag you run now; there is no downgrade.
   [Upgrade and roll back](../backup-restore/#upgrade-and-roll-back) has the
   full procedure, with a step to take first if you run a version older than
   2026.12.1.
2. Download the new release's `docker-compose.yml` (and
   `docker-compose.split.yml`, if you use it) over the old one, keeping `.env`,
   `docker-compose.override.yml` and a key file if you have one. The download
   URL has the same form as in the [Quickstart](../../tutorials/quickstart/),
   with the new tag.
3. Pull and restart:

   ```bash
   docker compose pull
   docker compose up -d
   ```

Migrations run automatically when the new container starts; with the split
topology, the API and the worker take turns on a database lock, so they run
once.

## Related

- [Quickstart](../../tutorials/quickstart/): the first install.
- [Put Purser behind a reverse proxy](../reverse-proxy/): HTTPS for remote access.
- [Use Purser over Tailscale](../tailscale/): HTTPS on a private network of your own devices.
- [Backup and restore](../backup-restore/): backups, restores, key rotation and upgrades.
- [Forgot your password](../forgot-password/): a reset code from the host, without touching the data or the key.
- [Configuration](../../reference/configuration/): every `PURSER_*` variable.
- [Encryption at rest](../../explanation/encryption-at-rest/): what the key protects.
