import type { ReactNode } from "react";
import { queryOptions, useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { QueryState } from "../../components/QueryState";
import { Badge, Card, CardTitle } from "../../components/ui";
import { CopyButton } from "../wizard/CopyButton";

type Network = components["schemas"]["NetworkOut"];

/** GET /config/network (#632): how this Purser is reached, read from the
 * deployment's environment. Admin only, like the rest of /config. */
export const networkQuery = queryOptions({
  queryKey: ["config", "network"],
  queryFn: async () => {
    const { data, error } = await api.GET("/config/network");
    if (error) throw new Error(errorDetail(error));
    return data!;
  },
});

/** The port agents use, for the switch steps: the public URL's own. */
function portOf(url: string): string {
  try {
    const u = new URL(url);
    return u.port || (u.protocol === "https:" ? "443" : "80");
  } catch {
    return "8000";
  }
}

function hostOf(requestHost: string): string {
  return requestHost.startsWith("[")
    ? requestHost.slice(0, requestHost.indexOf("]") + 1)
    : requestHost.split(":")[0];
}

/** Two spellings of one address compare equal (a trailing slash, the case). */
function sameOrigin(a: string, b: string): boolean {
  try {
    return new URL(a).origin === new URL(b).origin;
  } catch {
    return false;
  }
}

/** The page is open over HTTPS at an address Purser was not given as its
 * own. Purser serves plain HTTP only, so a proxy in front terminated TLS:
 * the proxy works and Purser has yet to be told (#771). */
function proxyUntold(net: Network, origin: string): boolean {
  return (
    net.reach !== "reverse_proxy" &&
    origin.startsWith("https://") &&
    !sameOrigin(origin, net.public_url)
  );
}

const Code = ({ children }: { children: string }) => (
  <code className="break-all rounded bg-muted px-1 py-0.5 font-mono text-xs">{children}</code>
);

/** Lines to copy into a file. Focusable: at phone width they scroll
 * sideways, and a keyboard user must be able to scroll them (WCAG 2.1.1). */
const Lines = ({ children }: { children: string }) => (
  <pre tabIndex={0} className="overflow-auto rounded bg-muted p-2 font-mono text-[11px]">
    {children}
  </pre>
);

const APPLY = (
  <>
    then run <Code>docker compose up -d</Code>
  </>
);

const ENV_FILE = (
  <>
    the <Code>.env</Code> file next to <Code>docker-compose.yml</Code>, on the machine Purser runs
    on
  </>
);

const PLAIN_HTTP =
  "On the home network the admin password and agent tokens travel unencrypted (plain HTTP), so do this only on a network you trust.";

function Mode({ net }: { net: Network }) {
  switch (net.reach) {
    case "this_machine":
      return (
        <p>
          Reachable from: <strong>this machine only</strong>.
        </p>
      );
    case "home_network":
      return (
        <p>
          Reachable from: <strong>your home network</strong> at <Code>{net.public_url}</Code>.
        </p>
      );
    case "reverse_proxy":
      return (
        <p>
          Reachable through: <strong>a reverse proxy</strong> at <Code>{net.public_url}</Code>.
          Purser serves plain HTTP behind it; the proxy decides who can reach that address.
        </p>
      );
    default:
      return (
        <p>
          Reachable from: <strong>not reported</strong>. This deployment does not tell Purser how
          its port is published (Docker Compose passes <Code>PURSER_BIND_ADDRESS</Code>), so this
          page does not guess.
        </p>
      );
  }
}

function AgentAddress({ net }: { net: Network }) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <span>Agents connect at</span>
      <Code>{net.mcp_url}</Code>
      <CopyButton text={net.mcp_url} />
    </div>
  );
}

/** Warnings about the configuration itself, from what the server reports. */
function Problems({ net }: { net: Network }) {
  if (net.reach === "home_network" && net.public_url_is_local) {
    return (
      <p role="alert" className="text-warning">
        <Code>PURSER_PUBLIC_URL</Code> still says <Code>{net.public_url}</Code>: agents on other
        machines are refused until it is this machine's address (or they use a name in{" "}
        <Code>PURSER_ALLOWED_HOSTS</Code>).
      </p>
    );
  }
  if (net.reach === "this_machine" && !net.public_url_is_local) {
    return (
      <p role="alert" className="text-warning">
        <Code>PURSER_PUBLIC_URL</Code> is <Code>{net.public_url}</Code>, but Purser's port is
        published on this machine only: other machines reach that address only through a proxy or
        tunnel you run on this machine.
      </p>
    );
  }
  return null;
}

/** The Purser UI is open at an address the MCP endpoint refuses (421), so
 * connection steps copied from this page would not work for an agent. */
function Mismatch({ net }: { net: Network }) {
  if (net.request_host_accepted) return null;
  const names = net.allowed_hosts.length ? `, ${net.allowed_hosts.join(", ")}` : "";
  return (
    <p role="alert" className="text-warning">
      You opened Purser at <Code>{net.request_host}</Code>, an address agents cannot use: Purser
      answers agents only at <Code>{net.public_url}</Code>
      {names}
      {" "}and <Code>localhost</Code> on its own machine. Give agents <Code>{net.mcp_url}</Code>, or
      add <Code>{hostOf(net.request_host)}</Code> to <Code>PURSER_ALLOWED_HOSTS</Code> in{" "}
      <Code>.env</Code> and run <Code>docker compose up -d</Code>.
    </p>
  );
}

function ProxyGuide({ net, children }: { net: Network; children: ReactNode }) {
  return (
    <a className="underline" href={net.proxy_guide_url} target="_blank" rel="noreferrer">
      {children}
    </a>
  );
}

/** Whether the proxy connects from this machine's own loopback address: a
 * proxy beside a `purser serve` run without Docker (under Compose the peer
 * is Docker's gateway, never loopback). */
function isLoopback(address: string): boolean {
  return address === "::1" || /^127\./.test(address);
}

/** The proxy's forwarded headers were not applied: Purser sees the proxy as
 * every visitor. The address it connected from is the value to set. Purser
 * trusts no proxy until FORWARDED_ALLOW_IPS names it (#784), a proxy on the
 * same machine included, which earlier versions trusted by default. */
function ForwardedFix({ net }: { net: Network }) {
  if (!net.via_proxy || net.forwarded_trusted !== false || !net.proxy_address) return null;
  const configured = net.forwarded_allow_ips;
  const why = configured ? (
    <>
      <Code>FORWARDED_ALLOW_IPS</Code> is <Code>{configured}</Code>, which does not include the
      address this proxy connects from.
    </>
  ) : (
    <>
      <Code>FORWARDED_ALLOW_IPS</Code> is not set, and Purser trusts no proxy until it names one.
    </>
  );
  const problem = (
    <p className="text-warning">
      Purser does not apply this proxy's forwarded headers, so every visitor looks like the proxy (
      <Code>{net.proxy_address}</Code>): the limit on failed sign-ins counts everyone together,
      and the audit log records the proxy's address instead of the visitor's. {why}
    </p>
  );
  if (isLoopback(net.proxy_address)) {
    return (
      <div role="alert" className="space-y-2">
        {problem}
        <p>
          The proxy runs on the same machine as Purser. Earlier versions of Purser trusted a proxy
          there without being told; this one does not. Set this variable in the environment{" "}
          <Code>purser serve</Code> starts with, then restart Purser:
        </p>
        <Lines>{`FORWARDED_ALLOW_IPS=${net.proxy_address}`}</Lines>
        <p>
          Any program on this machine can then claim to be any visitor, so only do this where
          you trust the programs that run on it. See{" "}
          <ProxyGuide net={net}>the reverse proxy guide</ProxyGuide>.
        </p>
      </div>
    );
  }
  const lines = [
    "services:",
    "  purser:",
    "    environment:",
    `      FORWARDED_ALLOW_IPS: ${net.proxy_address}`,
  ].join("\n");
  return (
    <div role="alert" className="space-y-2">
      {problem}
      <p>
        Name the proxy's address in <Code>docker-compose.override.yml</Code>, {APPLY}:
      </p>
      <Lines>{lines}</Lines>
      <p>
        Docker may give the proxy another address when the network is recreated;{" "}
        <ProxyGuide net={net}>the reverse proxy guide</ProxyGuide> shows how to pin it.
      </p>
    </div>
  );
}

/** FORWARDED_ALLOW_IPS believes every address (#784): any client can then
 * name the address Purser counts and records. Allowed, never silent. */
function TrustsEveryone({ net }: { net: Network }) {
  if (!net.forwarded_trusts_everyone) return null;
  return (
    <p role="alert" className="text-warning">
      <Code>{`FORWARDED_ALLOW_IPS=${net.forwarded_allow_ips ?? ""}`}</Code> trusts forwarded headers
      from every address, so any client can choose the address that the limit on failed sign-ins
      and wrong setup codes counts and the audit log records. List only the reverse proxy's
      address. See <ProxyGuide net={net}>the reverse proxy guide</ProxyGuide>.
    </p>
  );
}

/** A proxy is serving this page, and Purser still gives out another address. */
function ProxyUntold({ net, origin }: { net: Network; origin: string }) {
  return (
    <div className="space-y-2">
      <div role="alert" className="space-y-2">
        <p className="text-warning">
          You opened Purser through a reverse proxy, at <Code>{origin}</Code>, but Purser has not
          been told that this is its address. Until it is, links and connection steps still say{" "}
          <Code>{net.public_url}</Code>
          {net.request_host_accepted ? "" : `, agents that connect at ${origin}/mcp are refused`}
          {" "}and the sign-in cookie is not limited to HTTPS.
        </p>
        <p>
          To finish, set this line in {ENV_FILE}, {APPLY}:
        </p>
        <Lines>{`PURSER_PUBLIC_URL=${origin}`}</Lines>
      </div>
      <ForwardedFix net={net} />
      <p>
        <ProxyGuide net={net}>The reverse proxy guide</ProxyGuide> explains each setting.
      </p>
    </div>
  );
}

/** With a proxy configured: what Purser can check about it from here. */
function ProxyChecks({ net }: { net: Network }) {
  if (net.reach !== "reverse_proxy") return null;
  return (
    <div className="space-y-2">
      {net.port_reach === "this_machine" && (
        <p>Purser's own port is published on this machine only: everything else comes through the proxy.</p>
      )}
      {net.port_reach === "home_network" && (
        <p className="text-warning">
          Purser's own port is also published on the home network (
          <Code>{`PURSER_BIND_ADDRESS=${net.bind_address ?? ""}`}</Code>), so machines there can
          reach Purser over plain HTTP without going through the proxy. Unless the proxy runs on
          another machine, set <Code>PURSER_BIND_ADDRESS=127.0.0.1</Code> in <Code>.env</Code>,{" "}
          {APPLY}.
        </p>
      )}
      {!net.via_proxy && (
        <p className="text-muted-foreground">
          Open this page at <Code>{net.public_url}</Code> to have Purser check that it trusts the
          proxy's forwarded headers.
        </p>
      )}
      {net.via_proxy && net.forwarded_trusted === true && (
        <p>
          Purser trusts this proxy's forwarded headers: it sees each visitor's own address.
        </p>
      )}
      {net.via_proxy && net.forwarded_trusted === null && (
        <p className="text-muted-foreground">
          This proxy sends no <Code>X-Forwarded-For</Code> header, so Purser cannot tell visitors
          apart: the limit on failed sign-ins counts everyone together. See{" "}
          <ProxyGuide net={net}>the reverse proxy guide</ProxyGuide>.
        </p>
      )}
      <ForwardedFix net={net} />
    </div>
  );
}

function Way({
  title,
  current,
  summary,
  children,
}: {
  title: string;
  current: boolean;
  summary: ReactNode;
  children: ReactNode;
}) {
  return (
    <li className="space-y-1">
      <p>
        <strong>{title}</strong>
        {current && (
          <>
            {" "}
            <Badge variant="green">in use</Badge>
          </>
        )}
      </p>
      <p className="text-muted-foreground">{summary}</p>
      {!current && (
        <details className="text-muted-foreground">
          <summary className="cursor-pointer underline">How to switch to {title.toLowerCase()}</summary>
          <div className="mt-2 space-y-2">{children}</div>
        </details>
      )}
    </li>
  );
}

/** The three supported arrangements, the one in use marked, and for the
 * others the lines to change (#771). Only a Compose install reports a mode
 * these steps fit. */
function Ways({ net }: { net: Network }) {
  if (net.reach === "unknown") {
    return (
      <p className="text-muted-foreground">
        How to change it depends on how this Purser is deployed. See{" "}
        <a className="underline" href={net.guide_url} target="_blank" rel="noreferrer">
          the setup guide
        </a>{" "}
        for the home network and <ProxyGuide net={net}>the reverse proxy guide</ProxyGuide> for
        HTTPS.
      </p>
    );
  }
  // The port agents use on the home network is Purser's own, not the proxy's.
  const port = net.reach === "reverse_proxy" ? "8000" : portOf(net.public_url);
  const homeLines = [
    "PURSER_BIND_ADDRESS=0.0.0.0",
    `PURSER_PUBLIC_URL=http://<this machine's address>:${port}`,
    "PURSER_ALLOWED_HOSTS=<this machine's address>,<its name>,<its name>.local",
  ].join("\n");
  const proxyLines = [
    "PURSER_PUBLIC_URL=https://<the name the proxy serves>",
    "PURSER_BIND_ADDRESS=127.0.0.1",
  ].join("\n");
  return (
    <div className="space-y-3 border-t border-border pt-3">
      <p className="font-medium">The three ways to reach Purser</p>
      <ul className="space-y-4">
        <Way
          title="This machine only"
          current={net.reach === "this_machine"}
          summary="The default. Only this machine can open Purser: a browser on it, and agents installed on it."
        >
          <p>
            Remove the <Code>PURSER_BIND_ADDRESS</Code>, <Code>PURSER_PUBLIC_URL</Code> and{" "}
            <Code>PURSER_ALLOWED_HOSTS</Code> lines from {ENV_FILE}, {APPLY}.
          </p>
        </Way>
        <Way
          title="Your home network"
          current={net.reach === "home_network"}
          summary="Other machines at home can open Purser and connect agents to it, over plain HTTP."
        >
          <p>
            Add these lines to {ENV_FILE}, {APPLY}. The command in{" "}
            <a className="underline" href={net.guide_url} target="_blank" rel="noreferrer">
              the setup guide
            </a>{" "}
            fills them in for you.
          </p>
          <Lines>{homeLines}</Lines>
          <p>{PLAIN_HTTP}</p>
        </Way>
        <Way
          title="A reverse proxy"
          current={net.reach === "reverse_proxy"}
          summary="A proxy you run (Caddy, nginx, Traefik) serves Purser over HTTPS at a name of its own. Use it to encrypt traffic at home, and for anything beyond your home network, which is yours to secure: Purser does not test or support internet-facing setups."
        >
          <p>
            Purser does not obtain certificates itself. Set up the proxy first, following{" "}
            <ProxyGuide net={net}>the reverse proxy guide</ProxyGuide>, then set these lines in{" "}
            {ENV_FILE}, {APPLY}:
          </p>
          <Lines>{proxyLines}</Lines>
          <p>
            Then open this page through the proxy: Purser checks whether it trusts the proxy's
            forwarded headers and shows the line to add if it does not.
          </p>
        </Way>
      </ul>
      {net.reach === "home_network" && <p className="text-muted-foreground">{PLAIN_HTTP}</p>}
    </div>
  );
}

/** What stops an agent from connecting, or a proxy setup left half done. */
function Alerts({ net, origin }: { net: Network; origin: string }) {
  if (proxyUntold(net, origin)) return <ProxyUntold net={net} origin={origin} />;
  return (
    <>
      <Problems net={net} />
      <Mismatch net={net} />
    </>
  );
}

type Props = {
  /** The address this page is open at; the browser's own unless a test says. */
  origin?: string;
};

/** Settings -> General (#632, #771): whether Purser can be reached from this
 * machine only, from the home network or through a reverse proxy, the
 * address agents connect to, what Purser can check about the setup, and the
 * lines to change for each arrangement. Nothing here is saved by the page:
 * where the port is published and which address Purser answers to are read
 * from the deployment when Purser starts. Admin only: the route is. */
export default function Reachability({ origin = window.location.origin }: Props) {
  const query = useQuery(networkQuery);
  return (
    <Card>
      <CardTitle>How Purser is reached</CardTitle>
      <p className="mb-4 max-w-prose text-sm text-muted-foreground">
        Who can open Purser and where agents connect to it. This page cannot change it: which
        network port the machine opens and which address Purser answers to are set where Purser
        is installed and read when it starts. Below is what is in effect, what Purser can check,
        and the lines to change.
      </p>
      <QueryState query={query} what="how Purser is reached">
        {(net) => (
          <div className="space-y-3 text-sm">
            <Mode net={net} />
            <AgentAddress net={net} />
            {net.allowed_hosts.length > 0 && (
              <p className="text-muted-foreground">
                Also accepted by name: {net.allowed_hosts.join(", ")} (
                <Code>PURSER_ALLOWED_HOSTS</Code>).
              </p>
            )}
            <Alerts net={net} origin={origin} />
            <TrustsEveryone net={net} />
            <ProxyChecks net={net} />
            <Ways net={net} />
          </div>
        )}
      </QueryState>
    </Card>
  );
}

/** Settings -> Agents & API (#771): the address agents connect to and
 * anything about it that would stop them, next to the tokens they connect
 * with. The whole picture, and how to change it, is under General. */
export function ReachSummary({ origin = window.location.origin }: Props) {
  const query = useQuery(networkQuery);
  return (
    <Card>
      <CardTitle>Where agents connect</CardTitle>
      <QueryState query={query} what="how Purser is reached">
        {(net) => (
          <div className="space-y-3 text-sm">
            <AgentAddress net={net} />
            <Mode net={net} />
            <Alerts net={net} origin={origin} />
            <p className="text-muted-foreground">
              To let other machines reach Purser, or to put it behind HTTPS, see{" "}
              <Link className="underline" to="/settings/general">
                How Purser is reached
              </Link>{" "}
              under General.
            </p>
          </div>
        )}
      </QueryState>
    </Card>
  );
}
