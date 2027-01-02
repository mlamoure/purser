import { screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { mockApi, ok } from "../../test/api";
import { networkOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { claudeDesktopConfig, ClientInstructions, needsAllowHttp } from "./ClientInstructions";

const TOKEN = "synthetic-agent-token";

const MCP_URL = "http://192.0.2.10:8000/mcp";

describe("ClientInstructions", () => {
  beforeEach(() => mockApi({ "GET /config/network": ok(networkOut({ mcp_url: MCP_URL })) }));

  it("starts on Claude Code, registered for every folder at the address the server gives agents", async () => {
    const mcpUrl = MCP_URL;
    renderWithProviders(<ClientInstructions token={TOKEN} />);

    expect(
      await screen.findByText(
        `claude mcp add --transport http --scope user purser ${mcpUrl} --header "Authorization: Bearer ${TOKEN}"`,
      ),
    ).toBeInTheDocument();
  });

  it("gives OpenClaw a KEY=VALUE header, skips the probe and links to the guide", async () => {
    const { user } = renderWithProviders(<ClientInstructions token={TOKEN} />);
    await user.click(await screen.findByRole("button", { name: "OpenClaw" }));

    expect(screen.getByText(/^openclaw mcp add /).textContent).toBe(
      `openclaw mcp add purser --url ${MCP_URL} --transport streamable-http --header 'Authorization=Bearer ${TOKEN}' --no-probe`,
    );
    expect(screen.getByRole("link", { name: "Connect OpenClaw" })).toHaveAttribute(
      "href", "https://mlamoure.github.io/purser/how-to/connect-openclaw/",
    );
    expect(screen.queryByText(/restart the gateway/i)).not.toBeInTheDocument();
  });

  it("lets the keyboard reach a command that scrolls sideways", async () => {
    renderWithProviders(<ClientInstructions token={TOKEN} />);

    expect(await screen.findByText(/^claude mcp add /)).toHaveAttribute("tabindex", "0");
  });

  it("has a tab for every supported client", async () => {
    renderWithProviders(<ClientInstructions token={TOKEN} />);
    await screen.findByText(/^claude mcp add /);

    for (const name of ["Claude Code", "Claude Desktop", "Codex", "Gemini", "OpenClaw", "Meta Muse", "Other"]) {
      expect(screen.getByRole("button", { name })).toBeInTheDocument();
    }
  });

  it("gives Claude Desktop the bridge, and says the cloud connectors cannot reach a home server", async () => {
    const { user } = renderWithProviders(<ClientInstructions token={TOKEN} />);

    await user.click(await screen.findByRole("button", { name: "Claude Desktop" }));

    expect(screen.getByText(/"mcp-remote"/)).toBeInTheDocument();
    expect(screen.getByText(/"AUTH_HEADER": "Bearer synthetic-agent-token"/)).toBeInTheDocument();
    expect(screen.getByText(/connect\s+from the vendor's servers/)).toBeInTheDocument();
    expect(screen.queryByText(/claude mcp add/)).not.toBeInTheDocument();
  });

  it("switches the instructions per client", async () => {
    const { user } = renderWithProviders(<ClientInstructions token={TOKEN} />);

    await user.click(await screen.findByRole("button", { name: "Codex" }));
    expect(screen.getByText(/http_headers = \{ Authorization = "Bearer synthetic-agent-token" \}/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Gemini" }));
    expect(screen.getByText(/gemini mcp add --scope user --transport http/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Other" }));
    expect(screen.getByText(/"type": "http"/)).toBeInTheDocument();
  });
});

/** Word for word what Purser for Linux sends too: its `muse_gets_a_message_…`
 * test in `app/src/pages/access/words.rs` holds the same text. */
const MUSE_MESSAGE =
  "Connect to my Purser, the self-hosted personal finance app I run at home. It is on my tailnet and offers an MCP server over streamable HTTP at https://purser.tailnet.example/mcp, signed in with an API token sent as an Authorization: Bearer header. Build a custom connector for it. Ask me for the token through your secure credential prompt, not in this chat. Then call its describe tool, tell me which accounts you can see, and save the connection so you can use it in future conversations.";

describe("Meta Muse", () => {
  const openMuse = async (mcpUrl: string) => {
    mockApi({ "GET /config/network": ok(networkOut({ mcp_url: mcpUrl })) });
    const { user } = renderWithProviders(<ClientInstructions token={TOKEN} />);
    await user.click(await screen.findByRole("button", { name: "Meta Muse" }));
    return user;
  };

  it("fills in an https address, keeps the token out of the message and links to the guide", async () => {
    const user = await openMuse("https://purser.tailnet.example/mcp");

    expect(screen.getByText(/^Connect to my Purser/).textContent).toBe(MUSE_MESSAGE);
    await user.click(screen.getByRole("button", { name: "Copy" }));
    expect(await navigator.clipboard.readText()).toBe(MUSE_MESSAGE);
    expect(document.body.textContent).not.toContain(TOKEN);
    expect(screen.getByText(/Paste it there, never into the chat/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /put Purser on that network/ })).toHaveAttribute(
      "href",
      "https://mlamoure.github.io/purser/how-to/connect-muse/",
    );
    expect(screen.queryByText(/Muse cannot use/)).not.toBeInTheDocument();
    expect(screen.getByText(/PURSER_PUBLIC_URL/)).toBeInTheDocument();
  });

  it("shows an example address, and says to replace it, when Purser's own is plain HTTP", async () => {
    await openMuse(MCP_URL);

    const message = screen.getByText(/^Connect to my Purser/);
    expect(message).toHaveTextContent("https://purser.example.ts.net/mcp");
    expect(message).not.toHaveTextContent(MCP_URL);
    expect(document.body.textContent).not.toContain(TOKEN);
    expect(screen.getByText(/Muse cannot use/)).toHaveTextContent(MCP_URL);
    expect(screen.queryByText(/PURSER_PUBLIC_URL/)).not.toBeInTheDocument();
  });
});

describe("the Claude Desktop bridge config", () => {
  it("needs --allow-http only for plain HTTP off this machine", () => {
    expect(needsAllowHttp("http://localhost:8000/mcp")).toBe(false);
    expect(needsAllowHttp("http://127.0.0.1:8010/mcp")).toBe(false);
    expect(needsAllowHttp("https://purser.example.com/mcp")).toBe(false);
    expect(needsAllowHttp("http://192.168.1.20:8000/mcp")).toBe(true);
    expect(needsAllowHttp("http://homeserver.local:8000/mcp")).toBe(true);
  });

  it("adds the flag for a home-network address and keeps the token out of the arguments", () => {
    const lan = JSON.parse(claudeDesktopConfig("http://192.168.1.20:8000/mcp", TOKEN));
    expect(lan.mcpServers.purser.args).toEqual([
      "-y", "mcp-remote", "http://192.168.1.20:8000/mcp", "--allow-http",
      "--header", "Authorization:${AUTH_HEADER}",
    ]);
    expect(lan.mcpServers.purser.env).toEqual({ AUTH_HEADER: `Bearer ${TOKEN}` });

    const local = JSON.parse(claudeDesktopConfig("http://localhost:8000/mcp", TOKEN));
    expect(local.mcpServers.purser.args).not.toContain("--allow-http");
  });
});
