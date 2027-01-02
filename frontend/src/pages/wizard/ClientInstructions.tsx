import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { QueryState } from "../../components/QueryState";
import { Segmented } from "../../components/Segmented";
import { cn } from "../../lib/utils";
import { networkQuery } from "../settings/Reachability";
import { CopyButton } from "./CopyButton";

/** The MCP clients Purser documents, in the order people most often use them. */
const CLIENTS = [
  { id: "claude-code", label: "Claude Code" },
  { id: "claude-desktop", label: "Claude Desktop" },
  { id: "codex", label: "Codex" },
  { id: "gemini", label: "Gemini" },
  { id: "openclaw", label: "OpenClaw" },
  { id: "muse", label: "Meta Muse" },
  { id: "other", label: "Other" },
];

function Snippet({ text, wrap = false }: { text: string; wrap?: boolean }) {
  return (
    <div>
      {/* Focusable: a long command scrolls sideways, and a keyboard user
          must be able to scroll it (WCAG 2.1.1). */}
      <pre
        tabIndex={0}
        className={cn(
          "overflow-auto rounded bg-muted p-2 font-mono text-[11px]",
          wrap && "whitespace-pre-wrap break-words",
        )}
      >
        {text}
      </pre>
      <div className="mt-2">
        <CopyButton text={text} />
      </div>
    </div>
  );
}

/** Whether an MCP URL is plain HTTP on a host other than this machine. The
 * `mcp-remote` bridge refuses those unless told the network is trusted. */
export function needsAllowHttp(mcpUrl: string): boolean {
  const url = new URL(mcpUrl);
  return url.protocol === "http:" && !["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
}

/** Claude Desktop's local-server entry: the `mcp-remote` stdio bridge. The
 * header travels in an environment variable because some launchers split
 * arguments on spaces. */
export function claudeDesktopConfig(mcpUrl: string, token: string): string {
  return JSON.stringify(
    {
      mcpServers: {
        purser: {
          command: "npx",
          args: [
            "-y",
            "mcp-remote",
            mcpUrl,
            ...(needsAllowHttp(mcpUrl) ? ["--allow-http"] : []),
            "--header",
            "Authorization:${AUTH_HEADER}",
          ],
          env: { AUTH_HEADER: `Bearer ${token}` },
        },
      },
    },
    null,
    2,
  );
}

const OPENCLAW_DOCS = "https://mlamoure.github.io/purser/how-to/connect-openclaw/";
const MUSE_DOCS = "https://mlamoure.github.io/purser/how-to/connect-muse/";
/** Stands in for the tailnet address when Purser's own is not https. */
const EXAMPLE_TAILNET_MCP_URL = "https://purser.example.ts.net/mcp";

/** The chat message that has Muse build its own connector. It never holds the
 * token: Muse asks for that in a prompt of its own, outside the chat. */
function museMessage(mcpUrl: string): string {
  return (
    "Connect to my Purser, the self-hosted personal finance app I run at home. It is on my " +
    `tailnet and offers an MCP server over streamable HTTP at ${mcpUrl}, signed in with an API ` +
    "token sent as an Authorization: Bearer header. Build a custom connector for it. Ask me for " +
    "the token through your secure credential prompt, not in this chat. Then call its describe " +
    "tool, tell me which accounts you can see, and save the connection so you can use it in " +
    "future conversations."
  );
}

/** Copy-paste setup for each supported MCP client, with the token filled in
 * (except for Muse, whose message goes into a chat) and the address the server
 * gives agents (#874: the same one "Where agents connect" shows, not this
 * browser's). Shown wherever a token has just been
 * minted, by an admin: the wizard's last step and Settings -> Agents & API. */
export function ClientInstructions({ token }: { token: string }) {
  const [client, setClient] = useState("claude-code");
  const network = useQuery(networkQuery);
  if (!network.data) return <QueryState query={network} what="the address agents connect to" />;
  const mcpUrl = network.data.mcp_url;
  const isHttps = new URL(mcpUrl).protocol === "https:";
  const genericConfig = JSON.stringify(
    {
      mcpServers: {
        purser: {
          type: "http",
          url: mcpUrl,
          headers: { Authorization: `Bearer ${token}` },
        },
      },
    },
    null,
    2,
  );
  return (
    <div className="space-y-4">
      <Segmented
        label="Your client"
        className="w-fit max-w-full flex-wrap rounded-2xl"
        options={CLIENTS.map((c) => ({ value: c.id, label: c.label }))}
        value={client}
        onChange={setClient}
      />

      {client === "claude-code" && (
        <div className="space-y-3 text-sm">
          <p>
            Run this in a terminal on the machine where you use <b>Claude Code</b>, then start a
            new session (<code>claude --continue</code> keeps the conversation):
          </p>
          <Snippet text={`claude mcp add --transport http --scope user purser ${mcpUrl} --header "Authorization: Bearer ${token}"`} />
          <p className="text-xs text-muted-foreground">
            <code>--scope user</code> makes Purser available in every folder, not only the one
            the command ran in.
          </p>
        </div>
      )}

      {client === "claude-desktop" && (
        <div className="space-y-3 text-sm">
          <p>
            <b>Claude Desktop</b> reaches a server on your own machine or home network through a
            small bridge program, which needs <a className="underline" href="https://nodejs.org/"
              target="_blank" rel="noreferrer">Node.js</a>. Open <b>Settings</b>, then{" "}
            <b>Developer</b>, then <b>Edit Config</b>, and put this in{" "}
            <code>claude_desktop_config.json</code> (if the file already has{" "}
            <code>mcpServers</code>, add <code>purser</code> beside the others). Then quit and
            reopen Claude Desktop.
          </p>
          <Snippet text={claudeDesktopConfig(mcpUrl, token)} />
          <p className="text-xs text-muted-foreground">
            The Connectors dialog in claude.ai and Claude Desktop, and the ChatGPT app, connect
            from the vendor's servers, so they cannot reach a Purser on your own machine or
            home network.
          </p>
        </div>
      )}

      {client === "codex" && (
        <div className="space-y-3 text-sm">
          <p>
            <b>Codex</b> (OpenAI's agent: the CLI, desktop app and IDE extension share one
            config). Add this to <code>~/.codex/config.toml</code>, then restart Codex or open a
            new thread:
          </p>
          <Snippet text={`[mcp_servers.purser]\nurl = "${mcpUrl}"\nhttp_headers = { Authorization = "Bearer ${token}" }`} />
          <p>The file now holds the token, so make it readable only by you:</p>
          <Snippet text="chmod 600 ~/.codex/config.toml" />
          <p className="text-xs text-muted-foreground">
            To keep the token out of the file, write{" "}
            <code>bearer_token_env_var = "PURSER_TOKEN"</code> in place of the{" "}
            <code>http_headers</code> line and set <code>PURSER_TOKEN</code> wherever Codex
            starts. Check with <code>codex mcp list</code>. The ChatGPT app cannot reach a
            Purser on your own machine or home network.
          </p>
        </div>
      )}

      {client === "gemini" && (
        <div className="space-y-3 text-sm">
          <p>
            <b>Gemini CLI</b> and Gemini Code Assist share their settings. One command:
          </p>
          <Snippet text={`gemini mcp add --scope user --transport http --header "Authorization: Bearer ${token}" purser ${mcpUrl}`} />
          <p className="text-xs text-muted-foreground">
            <code>--scope user</code> makes Purser available in every folder. Gemini CLI
            loads MCP servers only in folders you have marked as trusted. The consumer Gemini
            app does not support custom MCP servers.
          </p>
        </div>
      )}

      {client === "openclaw" && (
        <div className="space-y-3 text-sm">
          <p>Run this command on the computer that runs the OpenClaw gateway.</p>
          <a className="underline" href={OPENCLAW_DOCS} target="_blank" rel="noreferrer">
            Connect OpenClaw
          </a>
          <Snippet text={`openclaw mcp add purser --url ${mcpUrl} --transport streamable-http --header 'Authorization=Bearer ${token}' --no-probe`} />
          <p className="text-xs text-muted-foreground">
            The command saves the connection without testing it.
          </p>
        </div>
      )}

      {client === "muse" && (
        <div className="space-y-3 text-sm">
          <p>
            <b>Meta Muse</b> runs in Meta's cloud and reaches Purser over your own Tailscale
            network. First{" "}
            <a className="underline" href={MUSE_DOCS} target="_blank" rel="noreferrer">
              put Purser on that network and let Muse join it
            </a>
            . Then send Muse this message:
          </p>
          <Snippet text={museMessage(isHttps ? mcpUrl : EXAMPLE_TAILNET_MCP_URL)} wrap />
          {!isHttps && (
            <p>
              Replace <code>{EXAMPLE_TAILNET_MCP_URL}</code> with the <code>https://</code>{" "}
              address Tailscale gives Purser, followed by <code>/mcp</code>. Muse cannot use{" "}
              <code>{mcpUrl}</code>.
            </p>
          )}
          <p className="text-xs text-muted-foreground">
            Muse asks for the token in a prompt of its own. Paste it there, never into the chat.
          </p>
        </div>
      )}

      {client === "other" && (
        <div className="space-y-3 text-sm">
          <p>Any MCP client that speaks streamable HTTP. The usual config shape:</p>
          <Snippet text={genericConfig} />
          <p className="text-xs text-muted-foreground">
            A client that only speaks stdio can use the bridge shown under Claude Desktop.
          </p>
        </div>
      )}

      {(client !== "muse" || isHttps) && (
        <p className="text-xs text-muted-foreground">
          The address above is the one Purser gives out (<code>PURSER_PUBLIC_URL</code>). If your
          agent reaches Purser at another address, change the host in the snippet.
        </p>
      )}
    </div>
  );
}
