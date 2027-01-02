---
title: Connect an agent
description: Find your MCP address, create an API token and check that your agent can reach Purser.
---

Connect your agent to Purser over MCP and check the connection. See
[How agents work with Purser](../../explanation/agents-and-purser/) for
what each client can do.

## The address to use

Use the address your agent can reach and add `/mcp`. Choose it based on
where the agent runs.

- **On the machine running Purser**, use `http://localhost:8000/mcp`.
- **On [another machine on your home network](../docker-compose/#another-machine-on-your-home-network)**,
  use `PURSER_PUBLIC_URL` with `/mcp` added, for example
  `http://192.168.1.20:8000/mcp`.
- **On your [Tailscale network](../tailscale/)**, use Purser's HTTPS
  address there, for example `https://purser.example.ts.net/mcp`. An agent
  in the cloud needs a way onto your network to reach a Purser at home.

## Create a token

A `read` token lets an agent see your finances and answer requests from the
Purser app. A `read + write` token also lets it make changes. The token screen
creates `read + write` unless you change it, and the wizard always does. Which
one you give an agent is your choice.

1. As an administrator, open **Settings → Agents & API → Tokens** in Purser.
   You can also create a token in the last step of the setup wizard.
2. Name the token, choose [what it allows](../../explanation/agents-and-purser/#tokens-and-what-they-allow)
   and set when it expires. If you're replacing a token, see
   [how to keep its audit history](../../explanation/security/#replace-a-credential-without-splitting-its-audit-history).
3. Choose **Create token**. Copy the token now. Purser shows it only once.
   You can also copy the instructions with your address and token filled in.

## Which clients can connect

| Client | Works with a Purser at home | How |
| --- | --- | --- |
| Claude Code | Yes | [One command](#claude-code) |
| Claude Desktop | Yes | [The `mcp-remote` bridge](#claude-desktop) in its config file |
| Codex (CLI, desktop app, IDE extension) | Yes | [`~/.codex/config.toml`](#codex) |
| Gemini CLI and Code Assist | Yes | [One command](#gemini-cli-and-code-assist) |
| OpenClaw | Yes | [Connect OpenClaw](../connect-openclaw/), or just [one command](#openclaw) |
| Meta Muse | Yes | [Connect Meta Muse](../connect-muse/) |
| Any other MCP client with streamable HTTP or stdio | Yes | [Generic config](#any-other-mcp-client) |
| claude.ai (web and mobile), and the Connectors dialog in Claude Desktop | No | They connect from Anthropic's servers, which cannot reach your machine or home network. |
| The ChatGPT app | No | It connects from OpenAI's servers, and accepts only OAuth or no authentication. Use Codex. |
| The consumer Gemini app | No | It does not support custom MCP servers. |

Purser does not test or support publishing your server on the public internet.

## Connect from your client

Use the steps for your client below. Replace `http://localhost:8000/mcp`
with your address and `YOUR_TOKEN` with the token you copied. For a client
that asks for a transport, choose streamable HTTP. For a header, enter
`Authorization: Bearer YOUR_TOKEN`. Restart the client after adding Purser.

### Claude Code

```bash
claude mcp add --transport http --scope user purser http://localhost:8000/mcp \
  --header "Authorization: Bearer YOUR_TOKEN"
```

`--scope user` registers Purser for every folder. Without it, Claude Code
registers the server only for the folder the command ran in, and Purser's
tools are missing everywhere else. Check with `claude mcp list`; `claude
--continue` reopens your last conversation with the new server loaded.

### Claude Desktop

Claude Desktop starts local MCP servers as programs, so it reaches Purser
through [`mcp-remote`](https://www.npmjs.com/package/mcp-remote), a small bridge
that needs [Node.js](https://nodejs.org/) installed. Open **Settings**, then
**Developer**, then **Edit Config**, and add `purser` to
`claude_desktop_config.json` (beside any servers already under `mcpServers`):

```json
{
  "mcpServers": {
    "purser": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "http://localhost:8000/mcp",
        "--header",
        "Authorization:${AUTH_HEADER}"
      ],
      "env": { "AUTH_HEADER": "Bearer YOUR_TOKEN" }
    }
  }
}
```

Quit and reopen Claude Desktop. When Purser runs on another machine on your
home network, use that address and add `"--allow-http"` after the address: the
bridge refuses a plain-HTTP address other than `localhost` unless you say the
network is trusted:

```json
"args": ["-y", "mcp-remote", "http://192.168.1.20:8000/mcp", "--allow-http", "--header", "Authorization:${AUTH_HEADER}"]
```

Do not use **Settings**, **Connectors**, **Add custom connector** for a Purser
at home: connectors are reached from Anthropic's servers.

### Codex

Codex (OpenAI's agent) shares one config across the CLI, desktop app and IDE
extension: `~/.codex/config.toml` (trusted projects can also use
`.codex/config.toml`). Add:

```toml
[mcp_servers.purser]
url = "http://localhost:8000/mcp"
http_headers = { Authorization = "Bearer YOUR_TOKEN" }
```

```bash
chmod 600 ~/.codex/config.toml
```

The file now holds the token, so keep it readable only by you. To keep the
token out of the file, name an environment variable instead:

```toml
[mcp_servers.purser]
url = "http://localhost:8000/mcp"
bearer_token_env_var = "PURSER_TOKEN"
```

`PURSER_TOKEN` must then be set wherever Codex starts; desktop apps may not
read your shell profile. Restart the app or open a new thread so Codex rebuilds
its tool list (`codex resume --last` reopens your last conversation), and check
with `codex mcp list`.

### OpenClaw

[Connect OpenClaw](../connect-openclaw/) has every step: the address, the
token, the Purser skill and answering requests from the Purser app. The short
version is one command on the gateway's machine:

```bash
openclaw mcp add purser --url http://localhost:8000/mcp \
  --transport streamable-http \
  --header "Authorization=Bearer YOUR_TOKEN" \
  --no-probe
```

OpenClaw takes the header with `=`, not with a colon. `--no-probe` saves the
entry without connecting, which OpenClaw requires while the gateway is running.

Or directly in `openclaw.json` under `mcp.servers`, with the token supplied
via environment variable:

```json
{
  "mcp": {
    "servers": {
      "purser": {
        "url": "http://localhost:8000/mcp",
        "transport": "streamable-http",
        "headers": { "Authorization": "Bearer ${PURSER_TOKEN}" }
      }
    }
  }
}
```

The gateway picks up the new entry by itself, unless you turned its config
reload off. Restart it if you added `PURSER_TOKEN` to its environment.

### Gemini CLI and Code Assist

Both share `~/.gemini/settings.json`, so one command covers both:

```bash
gemini mcp add --scope user --transport http \
  --header "Authorization: Bearer YOUR_TOKEN" \
  purser http://localhost:8000/mcp
```

`--scope user` registers Purser for every folder; the default is the current
project only. The command writes this to `settings.json`:

```json
{
  "mcpServers": {
    "purser": {
      "url": "http://localhost:8000/mcp",
      "type": "http",
      "headers": { "Authorization": "Bearer YOUR_TOKEN" }
    }
  }
}
```

Gemini CLI loads MCP servers only in folders you have marked as trusted: in an
untrusted folder `gemini mcp list` shows Purser as `Disabled`. Check with
`gemini mcp list`, which should show it as `Connected`.

### Meta Muse

Muse runs in Meta's cloud, so it joins your Tailscale network to reach Purser.
You then send it one message, and it asks for the token in a prompt of its
own. [Connect Meta Muse](../connect-muse/) has every step.

### Any other MCP client

```json
{
  "mcpServers": {
    "purser": {
      "type": "http",
      "url": "http://localhost:8000/mcp",
      "headers": { "Authorization": "Bearer YOUR_TOKEN" }
    }
  }
}
```

A client that only speaks stdio can use the `mcp-remote` bridge shown under
[Claude Desktop](#claude-desktop).

## Check the connection

The `describe` tool needs the `read` scope. With that scope, start each
new session by asking your agent “Call Purser's describe tool and tell me
which accounts and token scopes you see.”

Check the accounts and scopes against Purser. The answer also includes
the data model, amount conventions and category tree.

See the [MCP tool catalog](../../reference/mcp-tools/) and
[agent tool conventions](../../reference/agent-tools/) for details.

Your agent can load built-in skills such as [matching orders to charges](../../skills/orders-and-receipts/).
[Give your agent Purser's skills](../agent-skills/) explains how.

## If the connection fails

| Symptom | Cause | Fix |
| --- | --- | --- |
| Purser's tools are missing in some folders | The server was registered for one folder. | Register it again with `--scope user` (Claude Code, Gemini CLI). |
| HTTP 401 | The token is missing, mistyped, revoked or expired, or the header lacks the word `Bearer`. | Create a new token under **Settings -> Agents & API**. |
| `describe` reports a missing scope | The token lacks `read`. | Check the scopes you chose under **Settings → Agents & API → Tokens**. |
| HTTP 421 `misdirected request` | The client used an address other than `localhost`, the one in `PURSER_PUBLIC_URL` or a name in `PURSER_ALLOWED_HOSTS`. | Use the address the answer names, or add the name the client uses to `PURSER_ALLOWED_HOSTS` on the Purser host and restart it. |
| The bridge says `Non-HTTPS URLs are only allowed for localhost` | A plain-HTTP home-network address without the flag. | Add `--allow-http` after the address. |
| `gemini mcp list` shows Purser as `Disabled` | The current folder is not trusted in Gemini CLI. | Trust the folder when Gemini CLI asks, or start it in a folder you have trusted. |
| No answer from another machine | Purser listens on `127.0.0.1` only, or a firewall blocks the port. | [Another machine on your home network](../docker-compose/#another-machine-on-your-home-network). |
