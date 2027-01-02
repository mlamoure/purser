---
title: Deploy on Kubernetes with Helm
description: Install the Helm chart against an external Postgres with the encryption key in a Secret, review its locked-down defaults, optionally split the worker role, and see what each release is tested on.
---

Kubernetes with this chart is a supported way to run Purser, beside Docker
Compose (the [Quickstart](../../tutorials/quickstart/)). Every release is
tested on a cluster with it;
[What each release is tested on](#what-each-release-is-tested-on) says what
that covers and what it leaves to you.

The chart lives in the repository at `charts/purser`. Its default image is the
published `ghcr.io/mlamoure/purser`, tagged `v` + the chart's appVersion
(`appVersion` in `charts/purser/Chart.yaml`); to run your own build, push it to your registry
and set `image.repository`.

It runs the same one-image, multi-role design as every other deployment: an
`api` Deployment (`purser serve`) and an optional `worker`.

## Install

The chart is installed from a copy of the repository. Clone it at the release
you want to run, with its tag (`v` + the version, such as the latest release
the [Quickstart](../../tutorials/quickstart/) names) in place of
`vYYYY.M.PATCH`, so the chart's appVersion, and with it the default image, is
that release:

```bash
git clone --depth 1 --branch vYYYY.M.PATCH https://github.com/mlamoure/purser.git
cd purser
```

The chart ships no encryption key, database URL or password, and refuses to
render without them. Put them in a Secret first. The Secret must carry
`PURSER_ENCRYPTION_KEY` and `PURSER_DATABASE_URL`; every other key in it also
reaches the pods as an environment variable, so OIDC or AI-provider secrets can
live there too. Then install from the clone:

```bash
kubectl create secret generic purser-secrets \
  --from-literal=PURSER_ENCRYPTION_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
  --from-literal=PURSER_DATABASE_URL='postgresql+psycopg://purser:CHANGE_ME@db.example.com:5432/purser'

helm install purser charts/purser --set existingSecret=purser-secrets
```

**Record the encryption key** somewhere safe (read it back with
`kubectl get secret purser-secrets -o jsonpath='{.data.PURSER_ENCRYPTION_KEY}' | base64 -d`):
encrypted data is unrecoverable without it. `purser keygen` prints a key too.

Instead of `existingSecret` you can pass `secrets.encryptionKey` and
`secrets.databaseUrl` (plus `secrets.extra` for further secret variables), and
the chart creates the Secret. Those values then live in your Helm release
history, so prefer an existing Secret.

Then port-forward to reach the first-run wizard, and connect agents to `/mcp`
with a Bearer token exactly as elsewhere:

```bash
kubectl port-forward svc/purser 8000:8000
```

The wizard asks for the setup code, which every API pod prints to its log at
start until the admin account exists (the same code in each):

```bash
kubectl logs deploy/purser-api | grep setup_code
```

Once setup is complete, [choose a Purser app](../clients/). To use
Purser for Linux or Purser for Mac, make sure your desktop can reach the server over
HTTPS. The port-forward above provides browser access only.

## Postgres: external or bundled

`postgres.mode` chooses the database:

- **`external`** (default): bring your own database through the Secret's
  `PURSER_DATABASE_URL`. It needs the `ltree` and `pgcrypto` extensions. For
  CloudNativePG, point the URL at the cluster's read-write service, e.g.
  `postgresql+psycopg://purser:CHANGE_ME@purser-rw:5432/purser`. Under load
  each API pod opens up to 50 connections (10 stay open, the rest only while
  in use) and the worker about 10, so the database's `max_connections`
  (Postgres's default is 100) must cover `api.replicas` x 50 plus the worker.
- **`bundled`**: a single-replica Postgres StatefulSet in the release, for
  evaluation only. It has no backups. Set `postgres.password` (16 or more
  characters of letters, digits and `. _ ~ -`; `openssl rand -hex 24` gives
  one) or `postgres.existingSecret`. With `postgres.password` the chart keeps
  the password in its own Secret, and derives the app's database URL from it
  when you do not set one. With `postgres.existingSecret`, also set
  `secrets.databaseUrl` (or a top-level `existingSecret` with
  `PURSER_DATABASE_URL`). On a first install the API pod can restart a few
  times while the database starts; it becomes ready once Postgres answers.

## Secure defaults

Every pod runs as the image's unprivileged user (UID and GID 999) with
`runAsNonRoot`, a read-only root filesystem, no privilege escalation, every
Linux capability dropped and the `RuntimeDefault` seccomp profile. `/tmp` is a
size-limited `emptyDir`; Purser writes nothing else to disk. No service-account
token is mounted, because Purser never calls the Kubernetes API.

The chart refuses to render when:

- the encryption key or the database URL is missing;
- a secret-shaped variable (one whose name contains `SECRET`, `PASSWORD`,
  `TOKEN` or `API_KEY`, the encryption key or the database URL) is set under
  `env`, which renders as plain text in the pod spec: use `secrets.extra` or
  your Secret;
- more than one scheduler would run (see the worker split below);
- `image.digest` is not a `sha256:` digest.

| Value | Default | Notes |
|---|---|---|
| `image.repository` | `ghcr.io/mlamoure/purser` | The published image. |
| `image.tag` | empty: `v` + the chart's appVersion | The release tag format. |
| `image.digest` | empty | `sha256:...` pins the exact image. |
| `image.pullPolicy` | `IfNotPresent` | |
| `existingSecret` | empty | Recommended. Needs `PURSER_ENCRYPTION_KEY` and `PURSER_DATABASE_URL`. |
| `secrets.encryptionKey`, `secrets.databaseUrl` | empty | Required when `existingSecret` is not set. |
| `secrets.extra` | empty | Further secret variables for the chart's Secret. |
| `env` | `PURSER_LOG_LEVEL: INFO` | Plain settings for both roles. |
| `tmpSizeLimit` | `512Mi` | Size of each pod's `/tmp` volume; half of it is the largest Quicken for Mac data file the API accepts (below). |
| `postgres.mode` | `external` | `bundled` for evaluation only. |
| `postgres.password` | empty | Bundled mode only; no default. |
| `api.replicas` | `1` | Above 1 only with the worker enabled. |
| `api.resources` | requests 100m CPU, 256Mi; limits 1 CPU, 1Gi | An idle API holds about 155 MiB. |
| `worker.enabled` | `false` | |
| `worker.resources` | requests 50m CPU, 192Mi; limits 1 CPU, 1Gi | An idle worker holds about 95 MiB. |
| `service.type` | `ClusterIP` | |
| `ingress.enabled` | `false` | |
| `networkPolicy.enabled` | `false` | Ingress rules for the API and the bundled database. |
| `serviceAccount.automountToken` | `false` | |
| `podSecurityContext`, `containerSecurityContext` | locked down as above | |

Request bodies are capped at 32 MiB (`PURSER_MAX_REQUEST_BYTES`), which bounds
the memory a QIF or CSV import can take. A Quicken for Mac data file is the
exception: the Quicken upload routes (`POST /import/quicken`,
`POST /import/quicken/investments` and their previews) accept one of up to 1 GiB
(`PURSER_QUICKEN_MAX_FILE_BYTES`) and spool it to `/tmp`, where it needs about
twice the file's size while it is read, and `purser import-quicken` reads a
file you copy into the pod's `/tmp`. The chart sets
`PURSER_QUICKEN_MAX_FILE_BYTES` to half of `tmpSizeLimit`, so `/tmp` (512 MiB by
default) holds any upload the API accepts and a larger one is refused with 413.
For a file over 256 MiB, raise `tmpSizeLimit` to more than twice its size, for
example `--set tmpSizeLimit=2Gi` for one of up to 1 GiB. The file is read in
the API pod, whose memory limit (`api.resources.limits.memory`) bounds the
history it can import: see
[What reading the file costs](../move-from-quicken-mac/#what-reading-the-file-costs).

## Probes and migrations

Every role applies database migrations when it starts, before the API listens.
The startup probe calls `/healthz` and allows five minutes by default
(`api.startupProbe`), so long migrations are not killed. Readiness also uses
`/healthz`, which answers 200 only while the database answers, so a database
outage takes the pod out of the Service. Liveness checks only that the server
accepts connections, so a database outage does not restart the pod.

## HTTPS for the Purser apps

The API pod also serves HTTPS on port 8443, for the native Purser apps; the
Service carries it as the port named `https` (`service.httpsPort`, 8443).
Browsers and agents keep using port 8000. The certificate comes from a
certificate authority Purser creates in its database on the first start (its
private key encrypted with your encryption key), is signed in each pod for the
addresses Purser knows, and is replaced before it expires; see
[HTTPS for the Purser apps](../docker-compose/#https-for-the-purser-apps). The
probes use port 8000: one process serves both ports.

The "Connect a device" link (**Settings**, **Agents & API**, **Signed-in devices**)
names `PURSER_PUBLIC_URL`'s host on `service.httpsPort`, so publish both ports
on that address (a LoadBalancer Service, or your own TCP route) and list any
other name in `env.PURSER_ALLOWED_HOSTS`. With a NodePort Service the port
clients reach is the node port, not `service.httpsPort`: set
`env.PURSER_HTTPS_HOST_PORT` to it. `kubectl exec deploy/purser-api -- purser
admin connect-link` prints the link and the fingerprint from inside the pod. With the ingress (an
`https://` public URL) the link sends apps to the ingress with ordinary
certificate checks instead, and port 8443 need not be published.
`networkPolicy.enabled` admits both ports from the same peers.

## Optional worker split

By default the API process also runs the scheduler. To split jobs onto a
dedicated worker (same image, `purser worker`), enable it:

```bash
helm upgrade purser charts/purser --reuse-values --set worker.enabled=true
```

The chart then sets `PURSER_DISABLE_SCHEDULER=true` on the API pods, so only
the worker runs jobs. Exactly one scheduler ever runs: the chart pins the worker
to one replica, refuses `api.replicas` above 1 while there is no worker, and
uses the `Recreate` strategy for whichever Deployment runs the scheduler, so an
old and a new pod never overlap during a rollout.

With the worker enabled, each API pod can optionally run several serve
processes: set `env.PURSER_SERVE_PROCESSES`. Sign-in throttling then counts
in each process, so N processes allow N times the password guesses (see
[Serve with several processes](../docker-compose/#serve-with-several-processes)
for memory and connections, and raise the pod's `api.resources` to match).
Count each process like a replica for the database's `max_connections`.

Both roles apply database migrations when they start. They take turns on a
Postgres advisory lock, so pods starting together are safe: the second waits
for the first, then finds the schema already current.

## Ingress and TLS

The ingress is off by default, and the Service is a ClusterIP on port 8000
(and 8443 for the Purser apps).
`ingress.enabled=true` (with `ingress.host`, `className`, `tls` and
`annotations`) exposes it. Set `ingress.tls` to a Secret holding the
certificate, or terminate TLS in front of the ingress:

```yaml
ingress:
  enabled: true
  className: nginx
  host: purser.example.com
  tls:
    - secretName: purser-tls
      hosts: [purser.example.com]
```

With an ingress, the chart sets `PURSER_PUBLIC_URL` to `https://` plus
`ingress.host`. That URL drives secure cookies, the OIDC redirect URI, and the
host allowlist of the MCP endpoint, which rejects requests for any other host
(HTTP 421) unless `env.PURSER_ALLOWED_HOSTS` lists it. Set
`env.PURSER_PUBLIC_URL` yourself when users reach Purser at another URL or
through something other than this ingress. **Settings**, **General**
reports Purser as reached through a reverse proxy when the public URL is
`https://`; without an ingress the chart reports nothing, because the Service
and your network decide who can reach Purser, so the page says "not reported"
rather than guess. Set `env.PURSER_BIND_ADDRESS` to `0.0.0.0` when a
LoadBalancer or NodePort Service publishes Purser on your home network.

App settings go under `env`, which feeds both Deployments; a variable you set
there always replaces the value the chart would derive. Every `PURSER_*`
variable is documented in [Configuration](../../reference/configuration/).

Behind an ingress, every request reaches the pod from the ingress controller, so
set `env.FORWARDED_ALLOW_IPS` (the proxies whose forwarded headers Purser
applies; unset, none) to the ingress controller's own pod addresses, or a range
that holds only them. Not the cluster's pod network: that holds every pod, and
any pod that can reach Purser from a listed address chooses the client address
that sign-in throttling counts and the audit log records. Enable
`networkPolicy.enabled` with the controller's namespace in
`networkPolicy.apiIngressFrom` beside it, so that only the controller reaches
the API port ([Network policy](#network-policy)). A sidecar proxy in
the Purser pod (a service mesh or an authentication proxy) connects from
`127.0.0.1`, which earlier versions trusted by default and this one does not:
with such a sidecar, every visitor appears as `127.0.0.1` until you add
`127.0.0.1` to `env.FORWARDED_ALLOW_IPS`. Otherwise
[sign-in throttling](../../reference/configuration/#sign-in-throttling) counts
every client as one address. Throttle counts live in each pod: with
`api.replicas` above 1, each replica keeps its own.

## Network policy

`networkPolicy.enabled=true` limits ingress to the API ports (HTTP and HTTPS) to the peers in
`networkPolicy.apiIngressFrom` (by default, pods in the release's namespace;
add your ingress controller's namespace), refuses all ingress to the worker,
and lets only this release's Purser pods reach the bundled database. Egress is
not restricted: Purser calls your bank feed, OIDC provider, AI provider and
webhook targets. A network policy does something only when the cluster's
network plugin enforces policies; most do, but check yours.

## Upgrade

These are the server's steps in [Upgrade Purser](../upgrade/), the standard
procedure for every release.

Take a backup first; there is no downgrade.
[Upgrade and roll back](../backup-restore/#upgrade-and-roll-back) has the full
procedure, with a step to take first if you run a version older than
2026.12.1.

Then clone the repository at the new release's tag, as for the install, and
run `helm upgrade` for your release from that clone, with the values you
installed with. Migrations run when the new pods start, as
[Probes and migrations](#probes-and-migrations) describes.

## What each release is tested on

Before a release, the chart is installed from the candidate image on a real
cluster ([kind](https://kind.sigs.k8s.io/), running a current Kubernetes
version), in a namespace that enforces the `restricted` Pod Security Standard.
The test is `tests/e2e/run_helm_drill.py` in the repository; you can run it
yourself, with Docker 28 or later, kind, kubectl and Helm on your PATH. It
checks that:

- with the chart's defaults and your own database (`existingSecret`), the pods
  are admitted and become ready;
- first-run setup, writes over REST and an agent's read over MCP work through
  `kubectl port-forward`;
- the Service's HTTPS port answers a client that pins the certificate
  authority the "Connect a device" link names, and refuses one that does not;
- a replaced API pod serves the same data;
- `helm upgrade` with `worker.enabled=true` leaves exactly one scheduler and
  the data unchanged;
- `networkPolicy.enabled=true` is enforced: the API answers a pod in its own
  namespace and refuses one from another;
- `postgres.mode=bundled` binds its volume, becomes ready and takes first-run
  setup;
- `helm uninstall` removes the release's pods.

The test does not cover an ingress controller or TLS, a managed cluster and its
storage classes, a database operator such as CloudNativePG, or `api.replicas`
above 1. The chart supports them through its values, and they follow ordinary
Kubernetes practice, but try them in your own cluster first.
