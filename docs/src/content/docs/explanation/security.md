---
title: Security model
description: Access scopes, audit logs, correction history, sign-in throttling and encryption at rest.
---

Purser controls access through token scopes and records reads and writes in
an audit log. Posted transactions retain correction history. This page covers
those controls, sign-in protection and encryption; the authoritative spec is
design section 9.

## Scopes

Every token carries one or more scopes:

| Scope | Grants |
| --- | --- |
| `read` | Financial reads: transactions, ledger and bank balances, reports, tools and resources. |
| `write` | Every write: transactions, matches, transfers, rules, schedules, suggestions, value changes, holdings. |
| `admin` | Token and configuration management. |

A `read` token lets an agent see your finances and answer requests from the
Purser app. A `read + write` token, which the token screen creates unless you
change it, also lets it make changes. `admin` includes both. Which scopes an
agent gets is your choice.

See [How agents work with Purser](../agents-and-purser/#tokens-and-what-they-allow)
for examples of what your agent can do with each scope.

Over REST, editing a transaction, changing its tags, renaming, recoloring,
merging or deleting a tag, and deciding a suggestion return `204 No Content`
for a write-only token. Transaction and suggestion details, tag usage counts
and the number of past transactions a proposed tag rule would affect require
read access.

Historical edit previews and split-entry match previews require both read
and write access. A write-only token can make or undo the match and gets a
receipt identifying that match. Over REST, its URL is in the `Location`
header of the `204 No Content` response.

Account read access includes the bank-reported balance, available balance,
freshness and comparison basis, as well as transactions and the ledger balance.
Use `GET /accounts/{id}`, `GET /accounts/{id}/balance` or MCP `account_balance`;
each includes `bank_snapshot`. Permissions currently apply across the instance;
there are no per-account or per-tenant access lists.

Connection discovery is a configuration surface and remains admin-only, as do
credentials and setup. Mapping a delivered bank account needs write scope
(MCP `map_feed_accounts`, `POST /connections/map-accounts`); replacing the
feed of an account that already has one needs admin. Reading an account's
bank balances does not require that access. The bank snapshot never includes
credentials, bank account numbers or provider identifiers, even for an
administrator.

## Undo, not pre-approval

The safety net for an agent's writes is undo, not a review queue in front of
every change. Posted transactions are immutable: a correction is a linked
reversal pair, so nothing an agent does erases history. Every write is
recorded in the audit log against the token that made it, and a row's
**History** in the register says who made it.

Proposing is the agent's choice per call. When it carries out your request, it
writes directly. When it acts on its own initiative — a pattern it noticed, a
rule it thinks would help — it proposes instead: a rule stays a draft that
never runs until you activate it, and a schedule lands as a
[suggestion](../../how-to/suggestions/) for you to decide.

## Asking you before a write

You can also have Purser ask you before a few writes that are worth a second
look: closing a hand-valued asset (`dispose_asset`), a reconcile that posts an
adjustment (`reconcile_account`), setting or removing a starting balance
(`set_starting_balance`), and making another budget the active one
(`save_budget`). The setting is **Ask me before**, a tab of **Settings -> Agents &
API**; see [Ask before an agent writes](../../how-to/ask-before-writes/).

This is not a limit on the agent's token. The agent still acts with your
authority, and the setting is yours, not a ceiling the server puts on every
agent: it is **Off** until you turn it on, and it changes nothing about
what a token may do. What it adds is a moment where you, not the model, say
yes. The question uses MCP elicitation: the agent's app shows it in its own
dialog, with the figure Purser computed (the adjustment, the change in value),
and your answer goes back to Purser. If you say no, or close the dialog,
nothing is written, and the audit log records that you were asked and what you
answered.

It is a courtesy, not a security boundary. Purser cannot see who answered: the
answer is whatever the agent's app reports, so the audit log records it as
reported by the client. A compromised agent runtime, or a script holding the
agent's token, can answer yes itself, and the same writes are open to a
`write` token over the REST API without any question. What protects your
ledger is still the token's scope, the audit trail and reversal; revoke a
token you no longer trust.

Purser cannot know whether anyone is at the keyboard. An agent runtime that
runs with nobody present should not offer elicitation; with **Ask when the
agent's app can** such an agent then goes ahead as before, and with **Always
ask** it is refused and told where you can do the change yourself.

Every endpoint and tool declares the scope it requires; no route is open by
default. The few that answer without a token are deliberate: sign-in
(`POST /auth/login`, `GET /auth/methods`, and the single sign-on login and
callback), the [reset page](#passwords-and-reset-codes) (only with a reset
code), first-run setup (until the first administrator exists, and only
with the [setup code](#first-run-setup-and-the-setup-code)) and its status
probe `GET /auth/setup/status`, the four routes Purser's own apps
[sign in through](#signed-in-devices)
(`/.well-known/oauth-authorization-server`, `/oauth/authorize`,
`/oauth/token` and `/oauth/revoke`), `/healthz` (which also names the build: the
version, the commit, the build time and the schema revision, as public as the
source and the version in the API description), `/llms.txt`, `/source`, and
the API description (`/openapi.json`, `/docs` and `/redoc`).

## First-run setup and the setup code

A new Purser has no account, so one request has to work without a credential:
the one that creates the first administrator (`POST /auth/setup`, the setup
wizard's first step). Whoever makes it becomes the administrator and is then
shown the encryption key to record. Two callers could get there before you:

- **another device on your home network**, once Purser listens on it, and
- **a web page open in your own browser**, which can be made to send requests
  to an address on your machine or network (DNS rebinding), even when Purser
  listens on the machine only.

Neither can read Purser's log. So while no account exists, Purser holds a
one-time **setup code**, prints it to its log each time it starts, and refuses
to create the administrator without it. You, or the agent that installed
Purser for you, read it on the server (`docker compose logs purser | grep
setup_code`) and type it into the wizard.

- **What it is.** Sixteen random letters and digits (80 bits) from an alphabet
  without look-alike characters, shown as four groups of four. Capitals,
  spaces and hyphens do not matter when you type it.
- **One code until setup is done.** The code is created once and kept in the
  database, encrypted with your encryption key like Purser's other secrets.
  Every start prints the same code, so restarting Purser before setup neither
  locks you out nor changes the code, and every one of those log lines is
  valid. With several API replicas, each prints the same code.
- **Spent by setup.** Creating the administrator deletes the code in the same
  transaction. After that the route answers `409` "setup already completed"
  to every request, whatever code it carries (a request with no code at all is
  refused `422` as incomplete), and no code is printed again.
- **Guessing.** A wrong code is refused (`403`) and recorded in the audit log
  with the client's address, never with the code that was tried. After five
  wrong codes from one address, that address must wait (`429` with
  `Retry-After`: 30 seconds, doubling up to 15 minutes); the count is kept in
  memory per process, like the sign-in throttle, and only the first refusal of
  each wait is recorded, so a flood cannot fill the audit log. The throttle
  slows a guesser down; what makes guessing hopeless is the size of the code.
- **A guesser can make you wait.** The address is the one Purser sees (a
  proxy's `X-Forwarded-For` counts only from a proxy `FORWARDED_ALLOW_IPS`
  names, as for sign-in below), and it can be shared: a page in your own browser has your address, and where
  Docker shows every device as one address (Docker Desktop and Colima on a
  Mac) so does every device on your network. Such a guesser cannot complete
  setup, but for as long as it keeps guessing, your own attempts get the
  `429` too. When it stops, the wait is at most 15 minutes. To end it sooner,
  close the browser tabs you do not need, or make Purser listen on its own
  machine only again (remove `PURSER_BIND_ADDRESS` from `.env` and run
  `docker compose up -d`), then run `docker compose restart purser`, which
  clears the count.
- **Where it appears.** In that one log line, and nowhere else: not in any API
  response, not in the audit log, not in another log line. The setup status
  probe says only whether setup is still needed, never whether a code was
  right.

What the code does not do: it does not protect an account that already exists
(your password and tokens do), and it is no defence against someone who can
read the server's log or its database, who could do more than run the wizard.
If a new installation shows a sign-in form although you never created the
administrator, someone with that access got there first; see
[If someone else created the admin first](../../how-to/docker-compose/#if-someone-else-created-the-admin-first).

Everything else that answers before the first administrator exists gives
nothing away and changes nothing: the status probe and the sign-in methods are
booleans, sign-in has no account to sign in to, the health check, `/llms.txt`,
`/source` and the API description are the same for everyone, and `/mcp` needs
a token that only an administrator can create. One thing to know if you
configure single sign-on through environment variables before running the
wizard and switch on automatic provisioning: a person your identity provider
vouches for can then sign in first and becomes an ordinary member, never an
administrator; the wizard closes and the setup code is deleted. Run the
wizard before you enable provisioning.

## What an agent sees

You choose the agent and its access scopes. Data an agent reads into its
conversation may reach its model provider. On any MCP tool call or REST read,
the agent can ask Purser to leave out payee names, descriptions or individual
amounts the question does not need (`withhold`); nothing is left out unless it
asks. This is a privacy aid, not an access control: scopes decide what a token
can read. External account identifiers are omitted by default from MCP
responses. The audit log records, for every such call, whether privacy was used
and whether the answer returned identifiable data. See
[Privacy and agents](../../explanation/privacy-and-agents/) for how it works.

## No self-escalation for non-admin tokens

`POST /tokens` requires `admin` scope. A non-admin agent token cannot mint a
copy of itself or grant itself stronger scopes. An **admin-scoped API token can
create tokens**, just as an admin's browser session can. Reserve that scope for
trusted administration; it does not distinguish a human caller from automation.
An administrator can also create tokens from an app they approved for
[account access](#device-permissions).

## Replace a credential without splitting its audit history

In **Settings -> Agents & API**, choose **Replace credential for ...** under
**Integration identity** when creating the replacement. The new credential keeps
the same integration ID, with its own grant and effective permissions. Update the
agent to use it, then revoke the old credential. Creating a replacement does
not automatically revoke the old one. Enable **Show expired and revoked** if you
need to select an older credential. Only an administrator can create replacements,
and they must belong to that administrator's user.

Give separate integrations separate identities. A gateway credential shared by
several agents identifies the gateway. Purser cannot infer which agent used it.

## Who can revoke a token

Any token can revoke itself. A person signed in to the web UI sees and revokes
every token of their own account under **Settings -> Agents & API** (the **Tokens** tab;
their browsers and apps are on **Signed-in devices**, below),
and, for the admin, every agent token, since agent tokens are created under the
admin's account. An `admin`-scoped API token can revoke any token; an administrator with
[device permissions](#device-permissions) can do the same. Any other agent
token sees only itself in `GET /tokens` and can revoke only itself. A request
to revoke any other token gets the same `404` as a token that does not exist,
so a leaked read-only token can neither sign the admin out, nor cut off the
other agents, nor confirm that another token exists.

## Signed-in devices

To add a desktop, follow [Connect to your server](../../how-to/clients/#connect-to-your-server).

Every browser and every app signed in to Purser is one **signed-in device**
(an OAuth grant), listed under **Settings -> Agents & API -> Signed-in
devices** with its name, when it signed in and when it was last used. Each
person sees their own; an administrator sees everyone's. **Revoke** signs that
device out at once: its tokens stop working and its live connection closes.
Signing out, changing your password or redeeming a reset code signs your other
devices out the same way.

Native Purser apps sign in through Purser's own OAuth 2.1 authorization
server, so the app never sees your password and never learns whether you used
a password or single sign-on:

- The app reads `/.well-known/oauth-authorization-server` (RFC 8414), which
  also names this server's version and the oldest app version it accepts.
- It opens your browser at `/oauth/authorize` with PKCE (`S256`) and `state`,
  both required, and a return address on your own machine
  (`http://127.0.0.1:<port>/callback`, RFC 8252). You sign in on Purser's page
  as usual, then allow the app in one line: "Purser for Linux on your device
  will act as you." An unknown app, or a return address it may not use, gets
  an error page and is never redirected to.
- The app exchanges the one-time code (good for 60 seconds) at `/oauth/token`
  for an access token that lasts 15 minutes and a refresh token. Every refresh
  replaces both tokens at once, with no grace window: the old ones stop
  working, so an app must refresh one request at a time and use only the
  newest tokens, and a live connection or event subscription opened with
  the old access token ends: the app opens it again with the new one.
  Presenting an already used refresh token again, however long ago it was
  replaced, means a copy was taken, so Purser revokes that device entirely.
  A code used twice is treated the same way.
- An app that goes unused for `PURSER_GRANT_TTL_DAYS` (90 days by default) must
  sign in again. `/oauth/revoke` (RFC 7009) signs the app out from the app
  itself. It accepts any refresh token the app ever had, current or long
  replaced, so whoever holds an old one can sign that app out, as presenting
  it to `/oauth/token` would (a reused token revokes the device).

### Device permissions

When you sign in, check the account, app and device on the approval screen.
Only approve a request you started on a device you trust. The app can act
as you. If you are an administrator, this includes managing users, settings,
other devices and API tokens. Members keep their usual permissions.

Older app sign-ins keep their original limits. If you see
`browser_sign_in_required` on an administrative action, update the server
and sign out of the app, then sign in again and review the permissions.
Only the browser where you started a pairing request can approve it.

An app can ask first: `GET /auth/me` answers `role_access`. It is `false` when
the app signed in without your account's permissions, and every administrative
request will then be refused until you sign in again on that device. It is
`true` for a browser and for an API token, which is limited by its scopes alone.

Protect your desktop account and keyring. Someone with the device's refresh
token could act as you. If you lose control of a device, sign it out under
**Signed-in devices**. Review the audit log, other sign-ins, users and API
tokens. Revoke any credentials you do not recognize. Signing out a device
does not revoke API tokens it created.

Three things to know when you run Purser for apps:

- **Behind a proxy that terminates TLS**, list the proxy in
  `FORWARDED_ALLOW_IPS` (see
  [Put Purser behind a reverse proxy](../../how-to/reverse-proxy/#forwarded-headers-and-forwarded_allow_ips)). Purser describes itself to
  an app using the address and scheme the request arrived with; without
  trusting the proxy it sees plain `http`, and an app that connected over
  `https` refuses the mismatch.
- **Single sign-on from an app** works only when the app connects through
  `PURSER_PUBLIC_URL`: the identity provider always sends the browser back
  there, so a sign-in started at another address cannot resume.
- **Purser never asks the identity provider again** once someone has signed
  in. A person signed in only through SSO and then disabled at the provider
  keeps any signed-in app until it goes unused for `PURSER_GRANT_TTL_DAYS` or
  an administrator revokes it under **Signed-in devices**, just as a browser
  keeps its session until it ends.

## Reads are audited too

The audit log (**Settings -> Audit log**) opens on **Data shared**: what Purser returned to an authorized
integration, the accounts and dates identified in the response, fields withheld,
and the outcome. **Changes made**, **Access & permissions**, and **Technical
activity** keep mutations, grants and browser/system activity available separately.
Expand an entry for its authorization, evidence ID and linked activity.
Response summaries show recorded categories and counts; empty category, account
and withheld-field summaries are omitted. Recorded field paths remain available
under **Technical details**, even when no category was assigned.

Filters run on the server across the retained history, not just loaded entries.
Use **Load older entries** to continue, or **Export CSV/JSON** for every matching
entry. Filter URLs can be bookmarked. Dates show the browser's local timezone;
export timestamps include their UTC offset. Account, data-type, privacy and
external-identifier filters require recorded evidence, so they cannot match older
entries that lack it.

New records contain a field inventory and counts, not a copy of financial values.
An inventory can be partial when a response includes free text or exceeds inventory
limits. Requested coverage is separate from dates actually found in the response.
Historical entries explicitly state that detailed sharing information was not
recorded. They do not acquire guessed authorization or response data on upgrade.

Every REST answer, MCP tool result and financial MCP resource an integration
reads is recorded before Purser releases it. What holds none of your finances
(Purser's skill files, its list of tools, public pages such as `/llms.txt`) is
not recorded. If capture fails, Purser withholds the response: REST returns 503
and MCP returns an error. **A write may already have completed; check its state
before retrying.** REST integration responses above 16 MiB are withheld with
413; narrow the request. Browser activity remains best-effort so an
administrator can investigate an audit outage.

A separate completion record identifies an HTTP send or an MCP result returned to
the transport. Missing completion evidence appears as **Delivery uncertain**.
Purser cannot prove that a client received the data or where it forwarded it.
Capture-failure notices describe the current server process since its start, not
all servers or historical uptime.

Each mutation retains its before/after entry, linked to the call by request ID.
Audit access and exports require admin scope. Sensitive audit details and grant
snapshots are encrypted. Retention is finite and uniform (`audit_retention_days`,
default 90, floor 7), pruned nightly, including completion records. The page shows
the configured duration and earliest retained entry. The durable
[event stream](../../reference/events-webhooks/) is separate.

An event sent to an agent is audited whichever way it travels: a poll that
returns events and a webhook delivery the receiver accepts each write one
read entry under the agent's token, with the same record of whether amounts
were sent or withheld. A delivery's entry is written once, when the receiver
answers 2xx, never per retry. The delivery log itself (each attempt's status
for admin webhooks and for agents' subscriptions) and ended subscriptions are
kept for `PURSER_DELIVERY_RETENTION_DAYS` (30 by default) and then pruned;
a delivery still waiting is never pruned.

## A transaction's history

Each transaction has a history: who or what created it, when, and every
later change. The Purser UI shows it from the History button on a register
row; integrations read the same answer from `GET /transactions/{id}/history`
(`read` scope) or the MCP tool `get_transaction_history`. Any caller that may
read the transaction may read its history; the UI shows exactly what the API
returns.

- **Created** comes from the transaction's first row, not the current one: a
  bank transaction an agent later recategorized still reads as created by the bank
  feed, with the recategorization listed as a change. The source is a person
  signed in to the Purser UI, an API token (via MCP or the REST API), the bank
  feed (its provider and when it synced), a file import (the file type and
  when it was imported), or Purser itself (a reconciliation adjustment, a
  schedule's expected row, a transfer linked from two bank transactions, a starting
  balance, a balance true-up).
- **Changes** cover the whole correction chain, newest first and paged: a
  category set or changed (with where the category came from, when that was
  recorded), an edit (from -> to), a split, a match, a void and its restore,
  a conversion to a transfer, a pending row the bank posted, an accepted
  reconciliation adjustment. A manual entry whose match was undone keeps its
  history: the entry it re-opens reads as created when the entry was, with
  the match and its undoing as changes.
- **Names follow access.** A person's name (display name, else email) is
  shown to everyone who can read the row, including the owner of an API
  token. A token's own name, and when it was revoked, are shown only to a caller who
  may manage that token (see [Who can revoke a token](#who-can-revoke-a-token)):
  the token itself, its owner signed in to the web UI, or an `admin`-scoped
  token. Anyone else sees "an API token of" its owner. A token's owner says
  whether that person is you (`user.is_you`), so the web UI names another
  person's token with its owner. A browser sign-in is always shown as the
  person, never as a token.
- **Retention.** Who created a row and when live on the row and never expire.
  Changes come from the audit log, which keeps `audit_retention_days`; for a
  row older than that, with more changes than one history reads (2,000), or
  corrected more times than one history follows back (64), the answer says
  the list may be incomplete; in the last case it says who created the row
  only when it reached the first row, and otherwise leaves `created` empty
  rather than name a later row's maker. The Audit
  log link (each change's request ID) is offered only to callers that can
  open the Audit log.
- **Privacy.** A change's detail can quote a payee, a description or an
  amount ("Amount: -62.00 -> -64.18"). A call that passes `withhold` gets the
  detail without those values, and the answer names what it withheld, like
  every other read. Text someone wrote (a description, a void's note) keeps
  its words under `withhold=amount` but loses any amount of the transaction
  it quotes, however it is written (`1200`, `1,200`, `1200.00`), and any
  other number written with cents. The MCP
  tool returns 5 changes by default (the REST route 20) and leaves a change's
  empty keys out.

## Sign-in throttling

Password sign-in is throttled against online guessing. Failures are counted per
email and per client address: after five in a row for one email, or twenty from
one address, further attempts are refused with `429 Too Many Requests` and a
`Retry-After` header — before the password is even checked, so a locked-out
guesser learns nothing. The lockout starts at 30 seconds and doubles with each
further failure, up to 15 minutes. A successful sign-in clears its email's
count; the address count only fades with time, so one valid password cannot
cover a spray across other accounts. Every failed and every throttled attempt
is audited (`auth.login_failed`, `auth.login_throttled`) with the email as
entered and the client address — never the password.

A refused sign-in never says whether an account exists. An unknown email gets
the same `401` as a wrong password, and it takes as long: when there is no
password to check, Purser checks the guess against a stand-in hash, so the
response time gives nothing away either.

The counts live in memory, per process: a restart clears them, and each API
replica keeps its own. SSO sign-in and agent tokens never pass through it. The
limits are in [Configuration](../../reference/configuration/#sign-in-throttling).

The client address is the connection's own. Purser believes a proxy's
`X-Forwarded-For` only from the addresses `FORWARDED_ALLOW_IPS` lists, and from
none while it is unset, so a caller cannot pick a fresh address for every
guess by sending the header itself, from another machine or from the server
itself. Behind a reverse proxy, list the proxy's address there, and only it:
until then every visitor shares the proxy's address and one limit, and Purser
says so once in its log and under **Settings -> General**. See
[Put Purser behind a reverse proxy](../../how-to/reverse-proxy/#forwarded-headers-and-forwarded_allow_ips).

## Passwords and reset codes

A password is never shown, logged or written to the audit log, and only its
argon2 hash is stored. It can be changed or reset three ways, and in each the
person types the new password into Purser's own page:

- **Change password** (Settings, Your account) needs the current
  password and your own signed-in session with [device permissions](#device-permissions).
  API tokens cannot change passwords. A native app asks you to sign in again after the change. Wrong current passwords count toward
  [sign-in throttling](#sign-in-throttling) for that email. Every other
  signed-in device of the person (browser or app) is signed out, and the
  browser in use gets a fresh session, so a
  copy of its old cookie stops working.
- **An administrator** chooses **Reset password…** in a user's **⋯** menu on Settings, Users. Purser
  shows a one-time code once, which the administrator hands over; the
  administrator never knows the new password. Adding a user gives the same kind
  of code, so nobody ever chooses a password for someone else. It works once, for 24 hours. Only
  an administrator's own sign-in may issue one, never an API token.
- **The host command** `purser reset-password EMAIL` prints a one-time code in
  the terminal, for one hour. Whoever can run commands where Purser runs
  controls the installation already (the same reasoning as the
  [setup code](#first-run-setup-and-the-setup-code)), so it needs nothing else
  and works when nobody can sign in. The code goes to the command's own output,
  which `docker compose exec` returns to your terminal and does not add to the
  container's log.

A one-time code is 16 characters from the same unambiguous alphabet as the setup
code (80 random bits). Only its SHA-256 digest is stored, so a copy of the
database, even with the key, yields no usable code. Issuing a code
ends the account's password and every sign-in at once and for good, so whoever
knows the old password has nothing left to use, and the code is the only way
to set the next one. (A linked single sign-on identity still signs in.) Purser
does this by replacing the password's hash with that of a random secret it
throws away. Redeeming the code sets the new password and spends the code, in
one step that two requests at once cannot both win; a code replaced meanwhile
sets nothing. If the browser was signed in as someone else, that sign-in ends
too, so no other tab goes on as the previous person. A new code replaces the last one, and none is ever cancelled: a
reset made by mistake is finished by using the code. The reset page's
per-address limit, below, needs no password: where every visitor shares one
address, wrong codes from anyone make the page wait for everyone.

One administrator can replace a code another administrator issued, and use it.
So a code from the host command is treated differently: while it is
outstanding, Purser's web app and API refuse to replace it, whoever asks. Only
the command, run again, or its one-hour lapse ends it. That is the reset to
use for an administrator's account whose password someone else may know. The
account stays theirs only after the checks that
[Forgot your password](../../how-to/forgot-password/#if-someone-else-may-know-an-administrators-password)
lists, some of which come before the code is used: an administrator, an API
token or a single sign-on setting made with the account earlier can still
reset or sign in to it, and the code does not undo requests already under way
when its sessions ended.

API tokens survive all three paths: each is its own credential with its own
revoke, and ending them would disconnect the person's agents for a reason that
has nothing to do with them. [Disabling a person](#disabling-a-person) is
different: it ends their tokens too.

A change or a reset also wins over requests already under way. A sign-in that
was still checking the old password when the password changed is refused, as
if the password were wrong, and one that finished just before is ended with
the others. A change that was still checking the old password changes nothing.
So someone who keeps signing in, or keeps changing the password, with the old
one is left without a session. Sign-ins to one account still never wait for
each other.

The reset page (`POST /auth/password/reset`) is the one write besides first-run
setup that takes no token. It answers every refusal the same way (an unknown
email, a wrong, spent or expired code), compares the code in constant time, and
is throttled per client address, apart from sign-in, so someone who locked
sign-in out trying old passwords can still use a code. It is deliberately not
throttled per email: that would let anyone who knows your email keep you from
using your code, and the code's 80 bits are what stop guessing. A lockout lasts
at most 15 minutes, and `docker compose restart purser` clears it. Each wrong
code is audited with the email as entered, never the code; once an address must
wait, only the first refusal of that wait is audited.

### What an admin API token can and cannot do

Making someone an administrator needs an administrator's own sign-in: the web
app, or an app with [device permissions](#device-permissions). An API token, whatever its scopes, cannot create a user with the
admin role (`403`); it can create members, and is given the one-time code of
each member it creates. It cannot disable or enable a person, issue or read a code for anyone else,
replace a reset code, or change a password, and it cannot read the encryption
key once the key has been acknowledged. So a token cannot create an
administrator, sign in as them and use that account to reset anyone else's.

A token with the admin scope is still powerful, so give it only to an agent you
trust with the whole installation: it can read and change all data and
settings, create members (whose sign-ins cannot issue reset codes), mint more
tokens for its own user, send event webhooks to any address, change which
server the AI categorizer sends transactions to, allow new addresses for
agents' event webhooks, and change the single sign-on settings. With the last,
a token that points SSO at an identity provider it controls could sign in as an
existing account whose email that provider asserts as verified. For everyday
agent tasks, the scopes are `read` or `read + write`, never `admin`.

An account that signs in only through SSO has no password, and nothing here
gives it one: an administrator who set an account up for SSO expects to end it
at the identity provider, and a Purser password would outlive that. The first
administrator always has a password, so the host command can always recover the
installation. There is no MCP tool for any of this. See
[Forgot your password](../../how-to/forgot-password/).

## Disabling a person

An administrator, signed in themselves, can
[disable a person](../../how-to/disable-a-user/) who should no longer have
access:

- **Purser asks on every use.** This is what keeps the person out. A session, an app's token or an API token whose
  person is disabled is refused on every request, live connections close, and
  event subscriptions end before anything more is sent. Password sign-in,
  single sign-on, one-time codes and an app's sign-in are refused as well. The
  link to their single sign-on identity stays, so that Purser recognizes them
  and refuses them.
- **Their credentials end for good.** The password, every signed-in device and
  every API token are gone, so enabling the person later brings none of them
  back. Purser ends everything once more when it enables them, for a request
  that was still running when they were disabled.

Password sign-in answers a disabled person like a wrong password, so it does
not reveal which accounts exist. Single sign-on says that the account is
disabled, because the provider has vouched for who is asking.

Nobody can disable themselves, and the administrator who disables or enables
someone must still be signed in at that moment. So when two administrators
disable each other at once, one of them succeeds and stays. The same holds for
every administrator's action that changes who has access or where data is sent:
a request of a disabled administrator that was still running is refused, so it
cannot get them a code for another account. While a code from
the host command is waiting to be used, only the host command can enable that
person: otherwise another administrator could disable the owner, enable them
again and be handed the code.

## Single sign-on

SSO uses the OpenID Connect authorization code flow with state, nonce and
PKCE, and validates the id_token before any account lookup: an `RS256` or
`ES256` signature from the provider's published keys, then issuer, audience,
expiry and nonce. An SSO identity is the provider together with its subject.
A provider's email links to an existing account, or creates one, only when the
provider asserts it is verified, and an auto-created account is a member, never
an admin. An account linked to one identity refuses another identity from the
same provider until an admin unlinks it; a verified email moves it to a
different provider. Emails match regardless of letter case. Only an admin can change the SSO settings.
Password sign-in works whatever they say; while they are wrong, people who sign in
only through SSO cannot sign in. The full list of checks is in [Single sign-on with OIDC](../../how-to/oidc/#what-purser-checks).

## HTTPS for the Purser apps

The native Purser apps carry live financial data and stay signed in, and an
app cannot tell your home network from another that hands out the same
addresses. So they never use plain HTTP: Purser serves them HTTPS on a second
port with a certificate of its own. On its first start Purser creates a small
certificate authority; its private key is stored encrypted with your
encryption key, like Purser's other secrets, and is used only to sign the
server certificate. That certificate is made in memory by each start, never
stored, names only the addresses Purser knows, and is replaced with a fresh
key before it expires and when those addresses change.

An app learns which authority to trust from **Connect a device** (a link and a
QR code under **Settings**, **Agents & API**, **Signed-in devices**), which carries the
authority's SHA-256 fingerprint. The app then trusts that authority for that
Purser and nothing else: no "trust this certificate?" prompt, and no setting
that turns the check off. Only a signed-in person can read the link; an API
token cannot, so pairing never passes through an agent. The link
holds no secret, and signing in still happens in the app.

Pairing trusts what the link says the first time. The page that shows it is
served over the plain HTTP address, so someone who can alter traffic on your
network while you pair could hand the app a fingerprint of their own. Pair on
a network you trust, or check out of band: `purser admin connect-link` on the
machine Purser runs on (`docker compose exec purser purser admin
connect-link`) prints the same link, the fingerprint and a QR code without
that network. Browsers and agents keep the HTTP port, or your own HTTPS
reverse proxy.

Never add Purser's certificate authority to an operating system's, phone's
or browser's trusted certificates. A trusted authority vouches for every
website, and Purser's cannot be limited to Purser's own names (they differ
for every installation and change with your network), so anyone who obtained
its key could impersonate any site to that device. The apps trust it for
Purser alone.

If the HTTPS port cannot be served (the port is taken, the authority cannot
be read), Purser logs an error and keeps serving the HTTP port, and
**Connect a device** shows the reason instead of a link (the host command
checks the served certificate itself before it prints one);
`PURSER_HTTPS_PORT=0` turns it off. A copy started inert serves none.

### Replace Purser's certificate authority

`purser admin rotate-key` re-encrypts the authority's private key with
everything else but does not replace the authority. If you believe its key
was exposed (a database dump and the encryption key both left your
control), replace it:

1. Stop every `purser serve` process.
2. Delete the authority: `docker compose exec postgres psql -U purser -d
   purser -c 'DELETE FROM certificate_authority;'`.
3. Start Purser again. The first start creates a new authority (the log line
   `https port ready` names its fingerprint).
4. Pair every device again with **Connect a device**: the apps trust only the
   old authority, so they refuse the new one until they are paired.

## Requests from other sites

The web UI signs you in with a session cookie, and a browser sends that cookie
with any request to Purser, even one a page elsewhere triggers. So a write
made with the cookie is refused (`403`) when the browser reports that another
page sent it (`Sec-Fetch-Site`, or `Origin`). Reads, agent tokens and scripts
are not affected. Request bodies are capped at 32 MiB
(`PURSER_MAX_REQUEST_BYTES`), so no request, signed in or not, can make the
server hold more in memory. One kind of body may be larger: a Quicken for Mac
data file sent to `POST /import/quicken`, `POST /import/quicken/investments`
or their previews, up to
`PURSER_QUICKEN_MAX_FILE_BYTES` (1 GiB by default). Purser reads it only after
it has authenticated the caller with `read` and `write` scope, and spools it to a
temporary file on disk instead of holding it in memory.

## Event callbacks to an agent

Purser makes one kind of outgoing request on an agent's behalf. An agent can
follow [events](../../how-to/watch-for-events/) by polling, which sends
nothing out, or by subscribing to webhooks, which has Purser POST each event
to a callback address the agent names. Any token with the `read` scope can
subscribe, so where those requests may go is the administrator's decision, not
the agent's: `PURSER_EVENT_CALLBACK_ORIGINS` (**Event callback origins** in
**Settings -> Agents & API -> Events**) lists the allowed origins, and it is empty until
you add one. With nothing listed, Purser sends no event webhooks to agents.

Asking is not allowing. When an agent subscribes with an origin that is not
on the list, Purser refuses, sends nothing to it, and keeps the request so an
administrator can allow it with one click instead of typing it: the token
that asked, the origin, and how often. The decision stays with a person, or
with a token that person gave the `admin` scope. Purser does not allow a
receiver by itself, however private its address looks, because an agent that
has read a hostile memo or payee could otherwise point a standing feed of
amounts, dates and account paths at an address of someone else's choosing. A
`read` or `write` token cannot allow its own request, a token can have at most
five origins waiting, a request lapses after 30 days, and only a plain ASCII
`https` origin is recorded, so a name written with look-alike characters is
never put in front of you to approve.

A callback address must be an `https` URL without credentials whose origin
(scheme, host and port) is on the list exactly, and Purser never follows a
redirect from it. The list is the whole destination check. Purser does not
require a public address, because an agent gateway on a home network has a
private one, so a listed origin is somewhere any `read` token can have Purser
send a signed challenge, to any path on it. List only an origin that does
nothing but receive events, never one that also serves an admin interface or
another API.

Before the first delivery, Purser sends the address one signed challenge to
prove the receiver expects it; a token gets a few of these a minute, one at a
time. Each delivery is signed with a secret the subscribing agent supplied
(Standard Webhooks), so the receiver can tell it came from that subscription,
and carries ids, paths, dates and amounts, never a payee name or a
description. A subscription belongs to the token that made it and is a lease
of at most a week that the agent renews. It ends when the lease lapses, when
the token is revoked or expires, or when its origin is taken off the list;
an administrator can also end it under **Settings -> Agents & API ->
Events**. The
setting is described in [Configuration](../../reference/configuration/).

## Admin webhooks

An admin can also have Purser post events to a destination of their own
choosing: an [admin webhook](../../reference/events-webhooks/#webhooks), to a
receiver they run or to an OpenClaw gateway's agent hook
([Send events to OpenClaw](../../how-to/openclaw-webhooks/)). Only a token
with the `admin` scope can add, change, test or turn one off, and each of
those is written to the audit log. Because a person with that authority chose
the destination, an admin webhook carries more than an agent's event: the
amount, the accounts and the bank's own words (payee and description). It
needs no allowed origin, and it is the admin's to trust.

- **Proving the sender.** A secret signs each body (HMAC-SHA256). For a
  receiver that checks a token instead, the webhook can send one header,
  such as `Authorization: Bearer ...`. Both are stored encrypted, rotated by
  `purser admin rotate-key`, and never returned by the API, written to a log
  or put in the audit log. A header Purser sets itself, or a name or value
  that could split or redirect the request (a line break, a control
  character), is refused.
- **Tokens over http.** A token in a header can be read by anyone between
  Purser and an `http://` address. Purser accepts an `http` address for a
  webhook that sends one only when the address as written is a private,
  loopback or link-local IP, `100.64.0.0/10`, `localhost`, a single-label
  name, or a name under `.local`, `.internal`, `.home.arpa` or `.localhost`; anything else
  needs `https`. A host made only of digits (`134744072`, `0x5db8d822`) is
  read as the address a resolver would make of it. Purser does not check
  where a name resolves or where the connection goes, so on a network whose
  resolver answers for such names from outside, use `https`. Home receivers
  on a private address work without a certificate.
- **Credentials stay with their host.** An address with a user name or
  password in it is refused (it would be stored in clear and override the
  header). Moving a webhook to another scheme, host or port needs the header
  value or hook token entered again in the same change, so a credential
  given for one receiver is never sent to another.
- **Bounded requests.** Each request gets 10 seconds in all (20 for
  OpenClaw), only the status of the answer is read, a delivery run starts
  requests for about 30 seconds at most, and a webhook can be tested 3 times
  in 10 minutes. A refused request never echoes what was sent.
- **Redirects.** Purser never follows one, so the body and the header go to
  the address the admin gave or nowhere.
- **OpenClaw.** OpenClaw has one hook token for the whole gateway, and
  anyone holding it can start agent turns. Give Purser a token used for
  nothing else and limit `hooks.allowedAgentIds` to the agent meant to
  receive these events. The message says that text from a bank is data, not
  instructions, and OpenClaw wraps hook content as untrusted; the agent that
  answers should still have only the tools it needs.
- **What agents see does not change.** `GET /events` and the agents'
  subscriptions withhold exactly what they did before; the fuller body is
  for admin webhooks only.

## Encryption at rest

Encryption is required: Purser refuses to start without
`PURSER_ENCRYPTION_KEY`, and a canary row makes a wrong key fail closed at
startup. The key, the database URL and the OIDC and AI provider secrets can
also be read from files, which keeps them out of `docker inspect`; see
[Secrets in files](../../reference/configuration/#secrets-in-files). Descriptive text (payees, descriptions, memos, notes, audit detail),
the archived bank data, bank credentials and secrets are encrypted; amounts,
dates, statuses, category paths and ids stay plaintext so the database can
compute on them. Keyed hashes keep search and deduplication working without
letting a database dump confirm a guessed transaction. See
[Encryption at rest](../encryption-at-rest/) for the full model, what a dump
reveals, and key rotation.

## The raw archive underneath

Beneath the ledger, every bank payload is archived to `raw_fetches`
**append-only, before** anything touches the ledger — no code path may update or
delete it. The ledger is a projection that can always be re-derived from those
bytes, which is the last line of the trust story: even the ledger cannot quietly
diverge from what the bank actually sent. See [The ledger](../../explanation/ledger/).

## First administrator

The setup endpoint takes no token until the first administrator exists; it
takes the [setup code](#first-run-setup-and-the-setup-code) from Purser's log
instead, so a new instance can be reachable from your home network before you
run the wizard. Concurrent setup attempts serialize through a PostgreSQL
transaction lock, so exactly one can create the first administrator even when
multiple API processes run. Later attempts receive `409 Conflict`; a failed
transaction releases the lock.

## Reporting bugs and vulnerabilities

- **Bugs and feature requests:** open an issue at
  [github.com/mlamoure/purser/issues](https://github.com/mlamoure/purser/issues).
  Use synthetic data in examples; never paste real account numbers, tokens,
  access URLs or encryption keys.
- **Pull requests** are welcome. Purser is developed in a separate repository
  and published to GitHub as one commit per release, so a pull request is not
  merged as is: the maintainer applies the change upstream and it ships in the
  next release.
- **Security vulnerabilities:** report privately with **Report a
  vulnerability** on the repository's
  [Security tab](https://github.com/mlamoure/purser/security), never in a
  public issue. Fixes land in the latest release, the only supported version.
