import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight } from "lucide-react";
import { api, errorDetail } from "../../lib/api";
import { configQuery } from "../../lib/config";
import { categorizeStatusQuery } from "../../lib/categorize";
import { useIsAdmin } from "../../lib/useIsAdmin";
import { latest, relativeTime } from "../../lib/relativeTime";
import { cn } from "../../lib/utils";
import type { components } from "../../api/schema";
import { SETTINGS_GROUPS, useVisibleSections, type SettingsSection } from "./Layout";
import { bankGroups, connectionsQuery, isWaiting, needsLogin } from "./Connections";
import { inventoryQuery } from "./FeedStatus";
import { rulesQuery } from "./Rules";
import { priceStatusQuery } from "../../lib/prices";
import { tokensQuery } from "./Tokens";
import { usersQuery } from "./Users";

type SyncSchedule = components["schemas"]["SyncSchedule"];

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** A row's current state: what it says and how it reads. "ok" and the
 * problems carry a dot; "quiet" is a plain fact. */
type Tone = "ok" | "warn" | "bad" | "quiet";
type State = { text: string; tone: Tone };

const TONE_TEXT: Record<Tone, string> = {
  ok: "font-medium text-success",
  warn: "font-medium text-warning",
  bad: "font-medium text-destructive",
  quiet: "text-muted-foreground",
};
const TONE_DOT: Record<Tone, string | null> = {
  ok: "bg-success",
  warn: "bg-warning",
  bad: "bg-destructive",
  quiet: null,
};

function StateText({ state }: { state: State | null }) {
  if (!state) return null;
  const dot = TONE_DOT[state.tone];
  return (
    <span className={cn("inline-flex items-center gap-1.5 text-sm", TONE_TEXT[state.tone])}>
      {dot && <span aria-hidden="true" className={cn("h-2 w-2 shrink-0 rounded-full", dot)} />}
      {state.text}
    </span>
  );
}

/** One section as a link: its name, a line under it (what it is for, or
 * for Connections what it holds), and its state at the right. */
function Row({
  section,
  detail,
  state,
}: {
  section: SettingsSection;
  detail?: ReactNode;
  state?: State | null;
}) {
  return (
    <li>
      <Link
        to={`/settings/${section.path}`}
        className="flex flex-wrap items-center gap-x-4 gap-y-1.5 px-4 py-3.5 text-foreground hover:bg-muted/60 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring sm:px-5"
      >
        <span className="flex min-w-0 flex-[1_1_16rem] flex-col gap-0.5">
          <span className="font-semibold">{section.label}</span>
          <span className="text-sm text-muted-foreground">{detail ?? section.description}</span>
        </span>
        <StateText state={state ?? null} />
        <ChevronRight aria-hidden="true" className="h-4 w-4 shrink-0 text-muted-foreground" />
      </Link>
    </li>
  );
}

/** "every day at 6:30 AM", in the household time zone (decision 111). */
function scheduleWords(schedule: SyncSchedule): string {
  switch (schedule.preset) {
    case "hourly":
      return "every hour";
    case "every_6h":
      return "every 6 hours";
    case "every_12h":
      return "every 12 hours";
    default: {
      const time = new Date(Date.UTC(2000, 0, 1, schedule.hour ?? 6, schedule.minute ?? 30));
      const clock = time
        .toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit", timeZone: "UTC" })
        .replace(/[  ]/g, " ");
      return `every day at ${clock}`;
    }
  }
}

/** Connections: how many connections and mapped accounts, the schedule
 * (admin: it lives in GET /config), and the problem the Connections page
 * would lead with, else how long ago the last sync was. */
function ConnectionsRow({ section }: { section: SettingsSection }) {
  const isAdmin = useIsAdmin();
  const connections = useQuery(connectionsQuery);
  const inventory = useQuery(inventoryQuery);
  const config = useQuery({ ...configQuery, enabled: isAdmin });

  let detail: string | undefined;
  let state: State | null = null;
  if (connections.data) {
    const live = connections.data.filter((c) => c.status !== "disabled");
    if (live.length === 0) {
      state = { text: "No bank connected", tone: "quiet" };
    } else {
      const schedule = config.data
        ? ` Purser checks ${live.length === 1 ? "it" : "them"} ${scheduleWords(config.data.values.sync_schedule)}.`
        : "";
      if (inventory.data) {
        const accounts = inventory.data
          .flatMap((c) => c.logins)
          .flatMap((l) => l.accounts)
          .filter((a) => a.connected && a.account).length;
        detail = `${plural(live.length, "bank connection")} with ${plural(accounts, "account")}.${schedule}`;
        // The Connections page's own summary, worst first (#561).
        const groups = inventory.data.flatMap((i) => bankGroups(i, []));
        const rows = groups.flatMap((g) => g.rows);
        const login = groups.filter(needsLogin).length;
        const failing = groups.filter((g) => g.issue && !needsLogin(g)).length;
        const waiting = rows.filter(isWaiting).length;
        const stale = rows.filter((r) => r.inv?.stale && r.inv.connected).length;
        const refused = inventory.data.find((c) => c.access_refused)?.access_refused;
        if (refused) state = { text: refused, tone: "bad" };
        else if (login > 0) state = { text: `${plural(login, "bank")} need${login === 1 ? "s" : ""} a new login`, tone: "bad" };
        else if (failing > 0) state = { text: `${plural(failing, "bank")} report${failing === 1 ? "s" : ""} an error`, tone: "warn" };
        else if (waiting > 0) state = { text: `${plural(waiting, "account")} not in Purser yet`, tone: "warn" };
        else if (stale > 0)
          state = {
            text: `${plural(stale, "account")} not updated in over ${inventory.data[0]?.stale_days} days`,
            tone: "warn",
          };
      } else {
        detail = `${plural(live.length, "bank connection")}.${schedule}`;
      }
      if (!state) {
        const synced = relativeTime(latest(live.map((c) => c.last_fetch_at)));
        state = synced ? { text: `Synced ${synced}`, tone: "ok" } : { text: "Not synced yet", tone: "quiet" };
      }
    }
  }
  return <Row section={section} detail={detail} state={state} />;
}

/** Categories: whether AI categorization is on. */
function CategoriesRow({ section }: { section: SettingsSection }) {
  const ai = useQuery(categorizeStatusQuery);
  return (
    <Row
      section={section}
      state={ai.data ? { text: ai.data.configured ? "AI on" : "AI off", tone: "quiet" } : null}
    />
  );
}

/** Rules: the active ones, and drafts waiting for a look. */
function RulesRow({ section }: { section: SettingsSection }) {
  const rules = useQuery(rulesQuery);
  const parts: string[] = [];
  if (rules.data) {
    parts.push(plural(rules.data.filter((r) => r.state === "active").length, "rule"));
    const drafts = rules.data.filter((r) => r.state === "draft").length;
    if (drafts > 0) parts.push(`${plural(drafts, "draft")} to review`);
  }
  return <Row section={section} state={parts.length ? { text: parts.join(" · "), tone: "quiet" } : null} />;
}

/** Market data: how many symbols are priced, and whether any is stale. */
function MarketDataRow({ section }: { section: SettingsSection }) {
  const status = useQuery(priceStatusQuery);
  let state: State | null = null;
  if (status.data) {
    const symbols = status.data.symbols;
    const stale = symbols.filter((s) => s.stale).length;
    if (symbols.length === 0) state = { text: "No symbols to price", tone: "quiet" };
    else if (stale > 0) state = { text: `${stale} of ${plural(symbols.length, "price")} stale`, tone: "warn" };
    else state = { text: `${plural(symbols.length, "symbol")}, prices current`, tone: "ok" };
  }
  return <Row section={section} state={state} />;
}

/** Agents & API: the API tokens and when one was last used. */
function AgentsRow({ section }: { section: SettingsSection }) {
  const tokens = useQuery(tokensQuery(false));
  let state: State | null = null;
  if (tokens.data) {
    const api = tokens.data.filter((t) => t.kind === "api");
    if (api.length === 0) state = { text: "No tokens yet", tone: "quiet" };
    else {
      const used = relativeTime(latest(api.map((t) => t.last_used_at)));
      state = { text: `${plural(api.length, "token")} · ${used ? `last used ${used}` : "never used"}`, tone: "quiet" };
    }
  }
  return <Row section={section} state={state} />;
}

function GeneralRow({ section }: { section: SettingsSection }) {
  const config = useQuery(configQuery);
  return <Row section={section} state={config.data ? { text: config.data.values.timezone, tone: "quiet" } : null} />;
}

function UsersRow({ section }: { section: SettingsSection }) {
  const users = useQuery(usersQuery);
  let state: State | null = null;
  if (users.data) {
    const disabled = users.data.filter((u) => u.disabled_at).length;
    state = { text: `${plural(users.data.length, "user")}${disabled ? ` · ${disabled} disabled` : ""}`, tone: "quiet" };
  }
  return <Row section={section} state={state} />;
}

/** Security: how people sign in (password always works; single sign-on
 * when configured) and how long a sign-in lasts. */
function SecurityRow({ section }: { section: SettingsSection }) {
  const config = useQuery(configQuery);
  let state: State | null = null;
  if (config.data) {
    const { oidc_enabled, session_ttl_days } = config.data.values;
    const how = oidc_enabled ? "Password and single sign-on" : "Password sign-in";
    state = { text: `${how} · ${session_ttl_days}-day sessions`, tone: "quiet" };
  }
  return <Row section={section} state={state} />;
}

/** The newest change in the audit log (GET /audit, admin scope). */
const latestChangeQuery = {
  queryKey: ["audit", "latest-change"],
  queryFn: async () => {
    const { data, error } = await api.GET("/audit", { params: { query: { kind: "change", limit: 1 } } });
    if (error) throw new Error(errorDetail(error));
    return data?.items[0] ?? null;
  },
};

function AuditRow({ section }: { section: SettingsSection }) {
  const change = useQuery(latestChangeQuery);
  let state: State | null = null;
  if (change.isSuccess) {
    const when = relativeTime(change.data?.at);
    state = { text: when ? `Last change ${when}` : "No changes yet", tone: "quiet" };
  }
  return <Row section={section} state={state} />;
}

/** Each section's row. A row reads only what its own section reads, so a
 * member's rows (the non-admin sections) never make an admin-scoped call,
 * and a state that fails to load leaves just that row without one. */
const ROWS: Record<string, (props: { section: SettingsSection }) => ReactNode> = {
  connections: ConnectionsRow,
  categories: CategoriesRow,
  rules: RulesRow,
  "market-data": MarketDataRow,
  agents: AgentsRow,
  general: GeneralRow,
  users: UsersRow,
  security: SecurityRow,
  audit: AuditRow,
};

/** /settings (#827): every section this session may open, in its group,
 * with what it is for and how it stands now. */
export default function SettingsOverview() {
  const sections = useVisibleSections();
  return (
    <div className="space-y-6">
      {SETTINGS_GROUPS.map((group) => {
        const members = sections.filter((s) => s.group === group.key);
        if (members.length === 0) return null;
        const headingId = `settings-group-${group.key}`;
        return (
          <section key={group.key} aria-labelledby={headingId} className="space-y-2">
            <div className="flex flex-wrap items-baseline gap-x-2.5">
              <h2 id={headingId} className="text-base font-semibold">
                {group.label}
              </h2>
              {group.key === "admin" && (
                <span className="text-sm text-muted-foreground">Only administrators see these.</span>
              )}
            </div>
            <ul className="divide-y divide-border overflow-hidden rounded-xl border border-border bg-card">
              {members.map((section) => {
                const StateRow = ROWS[section.path];
                return StateRow ? (
                  <StateRow key={section.path} section={section} />
                ) : (
                  <Row key={section.path} section={section} />
                );
              })}
            </ul>
          </section>
        );
      })}
      <p className="text-sm text-muted-foreground">
        <a
          className="underline underline-offset-2 hover:text-foreground"
          href="https://github.com/sponsors/mlamoure"
          target="_blank"
          rel="noopener noreferrer"
        >
          Support Purser on GitHub
        </a>
      </p>
    </div>
  );
}
