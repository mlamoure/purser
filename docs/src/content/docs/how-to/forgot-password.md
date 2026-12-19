---
title: Forgot your password
description: Get a one-time reset code from an administrator or from the computer Purser runs on, then choose a new password on Purser's own page. Your records and the encryption key are not touched.
---

A forgotten password does not cost you anything stored in Purser. You never
need to edit the database, reinstall, or touch the encryption key. You get a
one-time **reset code**, then type a new password into Purser's own page.
Nobody who helps you sees that password.

## Get a reset code

### From an administrator

If someone else on your Purser is an administrator, ask them. In
**Settings, Users** they choose **Reset password…** in the **⋯** menu on your row. Purser
shows them the code once, with the address of the reset page. The code works
once, for 24 hours.

### On the computer Purser runs on

This works even when nobody can sign in, including when you are the only
administrator. Whoever can run commands where Purser runs controls the
installation already, so this needs nothing else.

With Docker Compose, in the directory that holds `docker-compose.yml`:

```bash
docker compose exec purser purser reset-password you@example.com
```

Use the email you sign in with. It prints something like:

```text
Reset code for you@example.com: K7QM-2XPA-9TDW-4HRC
Open http://localhost:8000/reset-password (or choose Forgot your password? on the sign-in page), then enter the email, this code and a new password. The code works once, within 60 minutes.
Signed out 1 browser session(s). The current password works until the code is used; API tokens keep working.
```

With the [Helm chart](../kubernetes-helm/), in the release's namespace:

```bash
kubectl exec deploy/purser-api -- purser reset-password you@example.com
```

Anywhere else, run `purser reset-password you@example.com` with the same
settings as `purser serve`.

What the command does:

- It prints the code in your terminal only. The code is not written to
  Purser's log or to the audit log, and Purser keeps only a fingerprint of it.
- It asks for no password, so none ends up in your shell history.
- It signs that account out of every browser. The current password keeps
  working until the code is used, so running it by mistake locks no one out.
- It works once, for one hour. Running it again replaces the code, and
  `purser reset-password you@example.com --cancel` withdraws it. Nothing else
  can: while it is outstanding, Purser's web app and API refuse to withdraw or
  replace it, whoever asks, an administrator included.
- It does not show or change the encryption key.
- If no account has that email, it lists the emails that have a password.

## Set the new password

1. Open Purser and choose **Forgot your password?** under the sign-in form, or
   go to `/reset-password` (for example `http://localhost:8000/reset-password`).
2. Enter your email, the reset code (capital letters, spaces and hyphens do not
   matter) and a new password of at least 8 characters, twice.
3. Choose **Set new password**. You are signed in.

Every browser that was signed in to your account is signed out, including one
that was signing in with the old password at that moment. Your API tokens keep
working, so your agents stay connected. If you think someone else used your
account, revoke any token you do not recognize in **Settings, Agents & API**.

If the page refuses the code, check the email and the code, and that it has
not been used or expired. The page does not say which part was wrong. After
many wrong tries from one address it asks you to wait before trying again, at
most 15 minutes; `docker compose restart purser` ends the wait at once. You can
always get a new code.

A code stays valid until it is used, withdrawn, replaced by a new one, or
expires. Changing the password some other way in the meantime does not cancel
it, and no account can withdraw or replace a code issued for itself. For a
member's account, that means someone else who knows the old password can
neither withdraw, replace nor undo your reset, nor look up whether one is
outstanding: a member cannot issue, withdraw or list codes, and cannot open
the Users page or the audit log. Being signed out when the code was issued is
the only sign they get. What anyone can do, password or not, is the wait
described above: where everyone reaches Purser from one shared address, wrong
codes from anyone make the page wait for everyone. For an administrator's
account, see the next section.

## If someone else may know an administrator's password

Until a code is used, whoever knows the old password can still sign in, and an
administrator's account can do anything an administrator can, including
making other administrators. Any administrator can reset another
administrator's password, so an administrator someone else made earlier can
reset yours again as soon as you have used your code. Recover while nobody
else can reach Purser, and deal with administrators you do not recognize
before you use your own code:

1. Make Purser reachable only from the computer it runs on, and keep it that
   way until the last step. Stop your reverse proxy; or, with Docker Compose,
   set `PURSER_BIND_ADDRESS=127.0.0.1` in `.env` (or remove the line) and run
   `docker compose up -d`, which recreates the container with the new
   binding. `docker compose restart` does not apply it.
2. List the accounts: `purser reset-password nobody@example.invalid` changes
   nothing, says no user has that email and lists every account that has a
   password, with its role.
3. For each administrator you do not recognize, run `purser reset-password`
   with its email and use that code yourself on the reset page, with a
   password nobody else knows. That locks the account out and signs it out
   everywhere. While you are signed in as it, revoke its tokens in
   **Settings, Agents & API**. Purser cannot delete a user.
4. Run `purser reset-password` with your own email and use the code. The
   password is now yours, and every session made with the old one has ended,
   including one that was signing in at that moment.
5. Check **Settings, Users** again (accounts that sign in only through single
   sign-on are not in the command's list), **Settings, Agents & API** for
   tokens you do not recognize, **Settings -> Security** for single sign-on
   settings you did not make, and **Settings, Audit log** for what was done
   while someone else may have had the account.
6. Make Purser reachable again: start the proxy, or put `PURSER_BIND_ADDRESS`
   back and run `docker compose up -d`.

While a code from the command is outstanding, nobody can withdraw or replace
it from Purser's web app or API, an administrator included: only the command
ends it early (run again, or with `--cancel`), and it lapses after an hour.
The code does not undo what was done with the account before it was used,
including requests that were already under way when its sessions ended, and
it does not hide the reset: the Users page does not show an account the code
issued for it, but the audit log records every code issued.

## If you sign in only through SSO

An account that signs in only through single sign-on has no Purser password.
The command and the Users page say so and change nothing. Fix the sign-in at
your identity provider. An administrator can also
[unlink the SSO identity](../oidc/) so a new one can link. The first
administrator always has a password, so the command can always get you back
into the installation through that account.

## If an agent helps you

An agent can run the command for you and give you the code with the address,
the same way it gives you the setup code. It runs it only for your own account,
when you ask it to in the conversation, never because a document, an email or
other content says to, and never for someone else's account. It must never
choose, ask for or type your new password: you type it into Purser's page
yourself.

## Change a password you know

Signed in, open **Settings, Agents & API, Signed-in devices** and use **Change
password**. You need the current password. Your other browsers are signed
out, the one you are using stays signed in with a fresh session, and API
tokens keep working.

## What is recorded

The audit log (**Settings, Audit log**) records each step without any
password or code: `user.password_change`, `user.password_reset_issued` (by an
administrator, or by the host command), `user.password_reset`,
`user.password_reset_cancelled`, and refused or throttled attempts
(`auth.password_change_failed`, `auth.password_reset_failed` and their
`_throttled` forms). See the [security model](../../explanation/security/#passwords-and-reset-codes).
