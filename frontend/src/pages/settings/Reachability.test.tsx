import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { fail, mockApi, ok } from "../../test/api";
import { networkOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import Reachability, { ReachSummary } from "./Reachability";

const GUIDE = networkOut().guide_url;
const PROXY_GUIDE = networkOut().proxy_guide_url;

/** The page as opened at `origin` (the browser's own address in the app). */
function renderWith(body: Record<string, unknown>, origin = "http://localhost:8000") {
  mockApi({ "GET /config/network": ok(body) });
  return renderWithProviders(<Reachability origin={origin} />);
}

/** The info box on changing it (#1065): set where Purser is installed, two
 * docs links in a new tab, and none of the .env lines the docs give. */
function expectToChange() {
  const note = within(screen.getByRole("note", { name: "To change this" }));
  expect(note.getByText("It is set where Purser is installed, not on this page.")).toBeInTheDocument();
  const guide = note.getByRole("link", { name: "Reach Purser from other machines" });
  expect(guide).toHaveAttribute("href", GUIDE);
  expect(guide).toHaveAttribute("target", "_blank");
  const proxy = note.getByRole("link", { name: "Put Purser behind a reverse proxy" });
  expect(proxy).toHaveAttribute("href", PROXY_GUIDE);
  expect(proxy).toHaveAttribute("target", "_blank");
  // No arrangement list: no title, no badge, no disclosure, no lines to copy
  // outside a warning's own fix.
  expect(screen.queryByText("The three ways to reach Purser")).not.toBeInTheDocument();
  expect(screen.queryByText("in use")).not.toBeInTheDocument();
  expect(screen.queryByText(/How to switch/)).not.toBeInTheDocument();
  for (const lines of document.querySelectorAll("pre")) {
    expect(lines.closest('[role="alert"]')).not.toBeNull();
  }
  expect(screen.queryByText(/<this machine's address>|<the name the proxy serves>/)).not.toBeInTheDocument();
}

const HOME = {
  reach: "home_network",
  public_url: "http://192.0.2.10:8000",
  mcp_url: "http://192.0.2.10:8000/mcp",
  bind_address: "0.0.0.0",
  port_reach: "home_network",
  public_url_is_local: false,
  request_host: "192.0.2.10:8000",
} as const;

const PROXY = {
  reach: "reverse_proxy",
  public_url: "https://purser.example.com",
  mcp_url: "https://purser.example.com/mcp",
  public_url_is_local: false,
  request_host: "purser.example.com",
} as const;

describe("Settings, General: how Purser is reached (#632, #771)", () => {
  it("says this machine only, the agent address, and where to change it (#1065)", async () => {
    renderWith(networkOut());

    expect(await screen.findByText("this machine only")).toBeInTheDocument();
    expect(screen.getByText("http://localhost:8000/mcp")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy" })).toBeInTheDocument();
    expectToChange();
    expect(screen.queryByText(/travel unencrypted/)).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("says home network at the public address, the other names, and that it is plain HTTP", async () => {
    renderWith(
      networkOut({
        ...HOME,
        allowed_hosts: ["192.0.2.10", "homeserver", "homeserver.local"],
        request_host: "homeserver.local:8000",
      }),
      "http://homeserver.local:8000",
    );

    expect(await screen.findByText("your home network")).toBeInTheDocument();
    expect(screen.getByText("http://192.0.2.10:8000")).toBeInTheDocument();
    expect(screen.getByText("http://192.0.2.10:8000/mcp")).toBeInTheDocument();
    expect(screen.getByText(/Also accepted by name: 192\.0\.2\.10, homeserver, homeserver\.local/)).toBeInTheDocument();
    // A fact about the mode in use, said once beside it, not as a warning.
    expect(screen.getAllByText(/travel unencrypted \(plain HTTP\)/)).toHaveLength(1);
    expectToChange();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("says when the mode is not reported, and points at the docs like every other state", async () => {
    renderWith(
      networkOut({ ...HOME, reach: "unknown", bind_address: null, port_reach: "unknown" }),
      "http://192.0.2.10:8000",
    );

    expect(await screen.findByText("not reported")).toBeInTheDocument();
    expect(screen.getByText("http://192.0.2.10:8000/mcp")).toBeInTheDocument();
    expect(screen.queryByText("this machine only")).not.toBeInTheDocument();
    expect(screen.queryByText("your home network")).not.toBeInTheDocument();
    expectToChange();
    expect(screen.queryByRole("link", { name: "the setup guide" })).not.toBeInTheDocument();
  });

  it("warns when the page is open at an address agents cannot use, and says how to fix it", async () => {
    renderWith(
      networkOut({
        ...HOME,
        allowed_hosts: ["homeserver"],
        request_host: "otherbox:8000",
        request_host_accepted: false,
      }),
      "http://otherbox:8000",
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("You opened Purser at otherbox:8000, an address agents cannot use");
    expect(alert).toHaveTextContent("only at http://192.0.2.10:8000, homeserver and localhost");
    expect(alert).toHaveTextContent("Give agents http://192.0.2.10:8000/mcp");
    expect(alert).toHaveTextContent("add otherbox to PURSER_ALLOWED_HOSTS");
  });

  it("warns when the home network is open but the public address still says localhost", async () => {
    renderWith(networkOut({ reach: "home_network", bind_address: "0.0.0.0", port_reach: "home_network" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("PURSER_PUBLIC_URL still says http://localhost:8000");
  });

  it("says why a failed read failed", async () => {
    mockApi({ "GET /config/network": fail(403, "requires scope: admin") });
    renderWithProviders(<Reachability />);

    expect(
      await screen.findByText("Could not load how Purser is reached: requires scope: admin"),
    ).toBeInTheDocument();
  });
});

describe("Settings, General: a reverse proxy in front (#771)", () => {
  it("notices a proxy Purser was not told about, and gives the line to finish with", async () => {
    // Opened over HTTPS while Purser still gives out its localhost address:
    // the proxy works, and PURSER_PUBLIC_URL is the step left.
    renderWith(
      networkOut({
        request_host: "purser.example.com",
        request_host_accepted: false,
        via_proxy: true,
        forwarded_trusted: false,
        proxy_address: "172.30.80.1",
      }),
      "https://purser.example.com",
    );

    const [untold, forwarded] = await screen.findAllByRole("alert");
    expect(untold).toHaveTextContent("You opened Purser through a reverse proxy, at https://purser.example.com");
    expect(untold).toHaveTextContent("has not been told that this is its address");
    expect(untold).toHaveTextContent("links and connection steps still say http://localhost:8000");
    expect(untold).toHaveTextContent("agents that connect at https://purser.example.com/mcp are refused");
    expect(untold).toHaveTextContent("PURSER_PUBLIC_URL=https://purser.example.com");
    // The proxy's own address, ready for the override file.
    expect(forwarded).toHaveTextContent("every visitor looks like the proxy (172.30.80.1)");
    expect(forwarded).toHaveTextContent("FORWARDED_ALLOW_IPS: 172.30.80.1");
    // One remedy, not two: the allowed-names advice would contradict it.
    expect(screen.queryByText(/an address agents cannot use/)).not.toBeInTheDocument();
    // The lines to copy here are the warnings' own fixes; the box stays.
    expectToChange();
  });

  it("reports a finished setup: the port private and the proxy's headers trusted", async () => {
    renderWith(
      networkOut({ ...PROXY, via_proxy: true, forwarded_trusted: true }),
      "https://purser.example.com",
    );

    expect(await screen.findByText("a reverse proxy")).toBeInTheDocument();
    expect(screen.getByText("https://purser.example.com/mcp")).toBeInTheDocument();
    expect(screen.getByText(/published on this machine only: everything else comes through the proxy/)).toBeInTheDocument();
    expect(screen.getByText(/Purser trusts this proxy's forwarded headers/)).toBeInTheDocument();
    expectToChange();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("gives the FORWARDED_ALLOW_IPS line when it does not trust the proxy's headers", async () => {
    renderWith(
      networkOut({ ...PROXY, via_proxy: true, forwarded_trusted: false, proxy_address: "172.30.80.1" }),
      "https://purser.example.com",
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("the limit on failed sign-ins counts everyone together");
    expect(alert).toHaveTextContent("FORWARDED_ALLOW_IPS: 172.30.80.1");
    expect(within(alert).getByRole("link", { name: "the reverse proxy guide" })).toHaveAttribute("href", PROXY_GUIDE);
  });

  it("says Purser trusts no proxy until FORWARDED_ALLOW_IPS names one (#784)", async () => {
    renderWith(
      networkOut({ ...PROXY, via_proxy: true, forwarded_trusted: false, proxy_address: "172.30.80.1" }),
      "https://purser.example.com",
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("FORWARDED_ALLOW_IPS is not set, and Purser trusts no proxy until it names one");
  });

  it("says when FORWARDED_ALLOW_IPS is set but leaves this proxy out", async () => {
    renderWith(
      networkOut({
        ...PROXY,
        via_proxy: true,
        forwarded_trusted: false,
        proxy_address: "172.30.80.1",
        forwarded_allow_ips: "172.30.80.10",
      }),
      "https://purser.example.com",
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("FORWARDED_ALLOW_IPS is 172.30.80.10, which does not include");
    expect(alert).toHaveTextContent("FORWARDED_ALLOW_IPS: 172.30.80.1");
  });

  it("gives a proxy on the same machine its own line, and says the default changed (#784)", async () => {
    // A native `purser serve` behind a proxy on the same machine: trusted by
    // default before #784, and the page is where an admin finds out.
    renderWith(
      networkOut({ ...PROXY, via_proxy: true, forwarded_trusted: false, proxy_address: "127.0.0.1" }),
      "https://purser.example.com",
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("every visitor looks like the proxy (127.0.0.1)");
    expect(alert).toHaveTextContent("Earlier versions of Purser trusted a proxy there without being told");
    expect(within(alert).getByText("FORWARDED_ALLOW_IPS=127.0.0.1")).toBeInTheDocument();
    // Not the Compose override: under Compose the proxy is never loopback.
    expect(alert).not.toHaveTextContent("docker-compose.override.yml");
    expect(alert).toHaveTextContent("Any program on this machine can then claim to be any visitor");
  });

  it("warns when FORWARDED_ALLOW_IPS trusts every address (#784)", async () => {
    renderWith(
      networkOut({
        ...PROXY,
        via_proxy: true,
        forwarded_trusted: true,
        forwarded_allow_ips: "0.0.0.0/0",
        forwarded_trusts_everyone: true,
      }),
      "https://purser.example.com",
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("FORWARDED_ALLOW_IPS=0.0.0.0/0 trusts forwarded headers from every address");
    expect(alert).toHaveTextContent("any client can choose the address");
    expect(alert).toHaveTextContent("List only the reverse proxy's address");
  });

  it("says the plain-HTTP port is still open beside the proxy", async () => {
    renderWith(
      networkOut({ ...PROXY, bind_address: "0.0.0.0", port_reach: "home_network", via_proxy: true, forwarded_trusted: true }),
      "https://purser.example.com",
    );

    expect(await screen.findByText(/also published on the home network/)).toBeInTheDocument();
    expect(screen.getByText("PURSER_BIND_ADDRESS=0.0.0.0")).toBeInTheDocument();
    expect(screen.getByText(/Unless the proxy runs on\s+another machine/)).toBeInTheDocument();
  });

  it("asks to be opened through the proxy when it was opened directly", async () => {
    renderWith(networkOut({ ...PROXY, request_host: "localhost:8000" }));

    expect(await screen.findByText(/to have Purser check that it trusts the\s+proxy's forwarded headers/)).toBeInTheDocument();
    expect(screen.queryByText(/Purser trusts this proxy's forwarded headers/)).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("Settings, Agents & API: where agents connect (#771)", () => {
  it("gives the address, how it is reached and the way to General, without the steps", async () => {
    mockApi({ "GET /config/network": ok(networkOut()) });
    renderWithProviders(<ReachSummary origin="http://localhost:8000" />);

    expect(await screen.findByText("http://localhost:8000/mcp")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Where agents connect" })).toBeInTheDocument();
    expect(screen.getByText("this machine only")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "How Purser is reached" })).toHaveAttribute("href", "/settings/general");
    expect(screen.queryByText("The three ways to reach Purser")).not.toBeInTheDocument();
    expect(screen.queryByText(/PURSER_BIND_ADDRESS/)).not.toBeInTheDocument();
  });

  it("still warns about an address that would stop an agent", async () => {
    mockApi({
      "GET /config/network": ok(
        networkOut({ ...HOME, request_host: "otherbox:8000", request_host_accepted: false }),
      ),
    });
    renderWithProviders(<ReachSummary origin="http://otherbox:8000" />);

    expect(await screen.findByRole("alert")).toHaveTextContent("an address agents cannot use");
  });
});
