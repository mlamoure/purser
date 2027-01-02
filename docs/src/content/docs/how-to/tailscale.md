---
title: Use Purser over Tailscale
description: Give Purser an https address on your own private Tailscale network, for your browser, the Purser apps and your agents, at home and away, without putting Purser on the internet.
---

Tailscale joins your own devices into a private network, called a tailnet,
wherever they are. With Purser on it, your phone, laptop and desktop open
Purser at one `https://` address, at home and away, with a certificate that
browsers and the Purser apps already trust. Purser stays off the internet:
only devices you let onto your tailnet can reach that address, and you still
sign in to Purser as usual.

You need:

- a Purser running with [Docker Compose](../docker-compose/), which the steps
  below assume;
- a [Tailscale account](https://tailscale.com/) where you are an admin;
- Tailscale on the machine Purser runs on, or beside Purser in Compose;
- Tailscale on every device that should reach Purser this way.

## Is Tailscale the right way for you

| Way | Good for | What it asks of you |
| --- | --- | --- |
| [Home network only](../docker-compose/#another-machine-on-your-home-network) | Using Purser at home, with no other company involved. | Browsers and agents use plain HTTP, so you trust the network. It does not work away from home. |
| [Your own reverse proxy](../reverse-proxy/) | An address on your own domain, for any device you allow, with nothing installed on it. | A domain name, a certificate and a proxy that you run. You decide who can reach it. |
| Tailscale (this page) | A trusted `https://` address for your own devices, at home and away. | An account with Tailscale, and its app on each device. |

You can change your mind later, and you can keep the home network address
beside the Tailscale one.

## What Tailscale costs and sees

- **Cost.** Tailscale has a free plan for personal use. Its
  [pricing page](https://tailscale.com/pricing) has the current limits.
- **Your finances.** Traffic between your devices is encrypted from one end to
  the other, and Tailscale says it cannot read the content.
- **Your devices.** Tailscale does know which devices you have. It collects
  details such as their names, operating systems and IP addresses; see its
  [privacy policy](https://tailscale.com/privacy-policy).
- **The machine's name.** The full name of each machine that gets a
  certificate is published in a public log. The log gives nobody access, but
  choose a machine name you do not mind being seen.

## Put Purser on your tailnet

Tailscale Serve gives Purser its `https://` address and certificate. First
open the **DNS** page of the Tailscale admin console, turn on **MagicDNS** if
it is off and, under **HTTPS Certificates**, choose **Enable HTTPS**. Then
follow one of the two sections below.

### Tailscale is already on the Purser machine

On the machine Purser runs on:

```bash
sudo tailscale serve --bg 8000
tailscale serve status
```

Leave out `sudo` on a Mac or on Windows. `--bg` keeps the address up after a
restart. The second command prints the address, for example
`https://purser-host.example.ts.net`. Use the port you publish if you moved
Purser off 8000 with `PURSER_HOST_PORT`. To stop serving it, run
`sudo tailscale serve --bg 8000 off`.

Purser also has to know that Tailscale passes requests on to it. Without this
the Purser apps refuse to sign in, and pages opened at the tailnet address can
refresh less often. Set `FORWARDED_ALLOW_IPS` to the address Tailscale
connects from: follow
[Give Purser a fixed network address](../reverse-proxy/#give-purser-a-fixed-network-address),
where Tailscale is the proxy installed on the Docker host. If Docker uses
another address on your machine, **Settings**, **General** in Purser shows it
when you open Purser at the tailnet address.

### Tailscale in Docker Compose

If the machine has no Tailscale, run it beside Purser. On the **Access
controls** page of the admin console, add a tag for Purser to your policy
file, inside `"tagOwners"` if the file already has that list:

```json
"tagOwners": {
  "tag:purser": ["autogroup:admin"],
},
```

A new tailnet lets every device reach every other. If you have changed those
rules, let your devices reach `tag:purser` on port 443.

Then open **Settings**, **Keys** and choose **Generate auth key**. Turn on
**Tags** and pick `tag:purser`; if device approval is already on, turn on
**Pre-approved** too. Put the key in a file named `ts.env` next to
`docker-compose.yml`, readable only by you:

```bash
(umask 077; printf 'TS_AUTHKEY=%s\n' 'tskey-auth-EXAMPLE' > ts.env)
```

Create `serve.json` in the same directory:

```json
{
  "TCP": { "443": { "HTTPS": true } },
  "Web": {
    "${TS_CERT_DOMAIN}:443": {
      "Handlers": { "/": { "Proxy": "http://172.30.80.20:8000" } }
    }
  }
}
```

Add this to `docker-compose.override.yml` (see
[Keep your changes in an override file](../docker-compose/#keep-your-changes-in-an-override-file)).
It gives each container a fixed address so that Purser can trust the
forwarded headers from Tailscale alone; pick another private range if
`172.30.80.0/24` is in use on your network:

```yaml
# docker-compose.override.yml
services:
  purser:
    environment:
      FORWARDED_ALLOW_IPS: 172.30.80.10
    networks:
      default:
        ipv4_address: 172.30.80.20
  postgres:
    networks:
      default:
        ipv4_address: 172.30.80.30
  tailscale:
    image: tailscale/tailscale:stable
    restart: unless-stopped
    hostname: purser
    env_file: ts.env
    environment:
      TS_HOSTNAME: purser
      TS_STATE_DIR: /var/lib/tailscale
      TS_USERSPACE: "true"
      TS_ACCEPT_DNS: "false"
      TS_SERVE_CONFIG: /config/serve.json
    volumes:
      - ts-state:/var/lib/tailscale
      # z lets the container read the file where SELinux is on (Fedora, RHEL)
      - ./serve.json:/config/serve.json:ro,z
    networks:
      default:
        ipv4_address: 172.30.80.10
networks:
  default:
    ipam:
      config:
        - subnet: 172.30.80.0/24
volumes:
  ts-state:
```

Docker applies a new address range only to a new network, so if Purser
already runs, stop it once with `docker compose down` (without `-v`, which
would delete your data). Then start it and read the address:

```bash
docker compose up -d
docker compose exec tailscale tailscale serve status
```

The first start takes up to a minute while Tailscale fetches the certificate.

In this setup only the container is on your tailnet, not the machine itself.
Install Tailscale on the machine too if you want to open the tailnet address
in a browser there.

## Tell Purser its tailnet address

Purser gives out one address: `PURSER_PUBLIC_URL`. It is in every link Purser
makes, in **Connect a device** and in the single sign-on redirect. Agents may
also use the names in `PURSER_ALLOWED_HOSTS`. Choose one of the two setups
below, then run `docker compose up -d`.

### Keep the home address and add the tailnet one

Choose this to go on using Purser at home as you do now, and to reach it over
Tailscale from an agent or from a device that is away. Leave
`PURSER_PUBLIC_URL` as it is and add the tailnet name, without `https://`, to
`PURSER_ALLOWED_HOSTS` in `.env`, after a comma if the line already lists
names:

```bash
PURSER_ALLOWED_HOSTS=192.168.1.20,homeserver,purser.example.ts.net
```

- **Browsers** can sign in with a password at either address.
- **Agents** can connect at either address, followed by `/mcp`.
- **Links and connection steps** still name the home address. In a link opened
  away from home, replace it with the tailnet address.
- **Single sign-on** works only when you start at the home address, because
  the identity provider sends the browser back there.
- **The sign-in cookie** is not limited to HTTPS, because the home address has
  none.
- **Settings**, **General**, opened at the tailnet address, says that it is an
  additional address and names the home address as the main one.

### Make the tailnet address the only one

Choose this when every device that uses Purser is on your tailnet. In `.env`,
replace the lines you have for these two settings:

```bash
PURSER_PUBLIC_URL=https://purser.example.ts.net
PURSER_BIND_ADDRESS=127.0.0.1
```

- **Links, connection steps and Connect a device** name the tailnet address.
- **The sign-in cookie** is sent over HTTPS only.
- **Single sign-on:** register `https://purser.example.ts.net/auth/oidc/callback`
  with your identity provider; see [Single sign-on with OIDC](../oidc/).
- **An agent on the Purser machine** can go on using
  `http://localhost:8000/mcp`.

**A device that is not on your tailnet can then no longer open Purser**, even
on your home network. Leaving the port open to the home network with
`PURSER_BIND_ADDRESS=0.0.0.0` does not help its browser: the old `http://`
address still opens, but the browser drops a sign-in cookie that is limited to
HTTPS, so nobody can stay signed in there. An agent with a token can still use
the old address if you leave the port open and list its host in
`PURSER_ALLOWED_HOSTS`.

## Check the address

On another device on your tailnet, open `https://purser.example.ts.net` and
sign in. The browser should show no certificate warning. Then open
**Settings**, **General**: with the tailnet address as the only one, **How
Purser is reached** names it and says that Purser trusts the proxy's forwarded
headers. The proxy is Tailscale.

## Connect the Purser apps

[Purser for Linux and Purser for Mac](../clients/) need an address that both the
app and the browser it opens for sign-in trust. The tailnet address is one, so
you need no reverse proxy and have no certificate fingerprint to compare. The
computer must be on your tailnet.

1. Open the tailnet address in a browser on that computer, to check that it
   loads without a warning.
2. If the tailnet address is the only one, copy the link from **Connect a
   device** as in [Connect to your server](../clients/#connect-to-your-server).
   If you kept the home address, that link names the home address: type
   `https://purser.example.ts.net` in the app instead.
3. Sign in in the browser the app opens. If you kept the home address, use
   your password: single sign-on works only through the address in
   `PURSER_PUBLIC_URL`.

An app you connected earlier keeps the address it was connected with. Connect
it again to move it to the tailnet address.

## Connect an agent

An agent on a device on your tailnet connects to
`https://purser.example.ts.net/mcp` with a token; see
[Connect an agent](../connect-an-agent/). [OpenClaw](../connect-openclaw/)
connects this way when its gateway's machine is on your tailnet. An agent that
runs in its maker's cloud can connect only if it can join your tailnet as a
device. [Meta Muse](../connect-muse/) can, and its page shows how to limit that
device to Purser.

## If something fails

| Symptom | Cause | Fix |
| --- | --- | --- |
| The address does not open | The device is not connected to your tailnet, MagicDNS is off, or an access rule stops it. | Connect Tailscale on the device, then check the **DNS** and **Access controls** pages. |
| A certificate error on the tailnet address | HTTPS certificates are off for the tailnet, or the first certificate is still being fetched. | On the **DNS** page, under **HTTPS Certificates**, choose **Enable HTTPS** and wait a minute. |
| The Tailscale container restarts over and over, and its log says `open /config/serve.json: permission denied` | SELinux on the Docker host stops the container from reading the file. | Keep the `,z` at the end of the `serve.json` line in the override file, then run `docker compose up -d` again. |
| An agent gets HTTP 421 `misdirected request` | Purser does not know the name the agent used. | Add it to `PURSER_ALLOWED_HOSTS` and restart Purser. |
| A Purser app refuses to sign in at the tailnet address, for example because "the server calls itself" an `http://` address | Purser does not trust Tailscale's forwarded headers. | Set `FORWARDED_ALLOW_IPS`: see [Put Purser on your tailnet](#put-purser-on-your-tailnet). |
| You sign in at the old `http://` address and are signed out at once | The tailnet address is the only one, so the cookie needs HTTPS. | Use the tailnet address, or [keep both](#keep-the-home-address-and-add-the-tailnet-one). |
| Single sign-on ends in `OIDC state mismatch` | You started at an address other than `PURSER_PUBLIC_URL`. | Start at that address, or sign in with your password. |

## Related

- [Run with Docker Compose](../docker-compose/): `.env`, the override file and
  the home network setup.
- [Put Purser behind a reverse proxy](../reverse-proxy/): forwarded headers and
  what `PURSER_PUBLIC_URL` decides.
- [Configuration](../../reference/configuration/): every `PURSER_*` variable.
- [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) and
  [HTTPS certificates](https://tailscale.com/docs/how-to/set-up-https-certificates)
  in Tailscale's documentation.
