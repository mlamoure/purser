import { useId } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import { cn } from "../../lib/utils";
import { useIsAdmin } from "../../lib/useIsAdmin";
import { Card } from "../../components/ui";
import { PageHeader } from "../../components/PageHeader";

/** A tab of a section, at /settings/<section>/<path> ("" is the section's
 * own URL). An `adminOnly` tab works like an admin-only section. */
export type SettingsTab = { path: string; label: string; adminOnly: boolean };

/** The groups Settings' sections are listed in (#827). "admin" holds the
 * admin-only sections, so a member sees neither them nor the group. */
export type SettingsGroupKey = "finances" | "agents" | "you" | "admin";

export const SETTINGS_GROUPS: { key: SettingsGroupKey; label: string }[] = [
  { key: "finances", label: "Your finances" },
  { key: "agents", label: "Agents" },
  { key: "you", label: "You" },
  { key: "admin", label: "Administration" },
];

export type SettingsSection = {
  path: string;
  label: string;
  /** One line saying what the section is for: the overview's row and the
   * section page's subtitle. */
  description: string;
  group: SettingsGroupKey;
  adminOnly: boolean;
  tabs?: SettingsTab[];
};

/** Settings' sections, in sub-navigation order (#542), grouped (#827).
 * `adminOnly` sections read admin-scoped endpoints throughout (GET/PUT
 * /config, /users, /audit), so a member session neither sees them nor calls
 * them. The others work with a member's read + write scopes; their
 * admin-only parts are gated inside the page (Connections, Market data,
 * Categories, Agents & API) or are a tab of their own (Categories' AI
 * categorization; Agents & API's Events and Ask me before). */
export const SETTINGS_SECTIONS: SettingsSection[] = [
  {
    path: "connections",
    label: "Connections",
    description: "Your banks by provider, how often Purser checks them, and older history.",
    group: "finances",
    adminOnly: false,
  },
  {
    path: "categories",
    label: "Categories",
    description: "Your category list and optional AI categorization.",
    group: "finances",
    adminOnly: false,
    // The category set and the optional AI categorizer; the rules that file
    // rows are a section of their own (decision 241).
    tabs: [
      { path: "", label: "Categories", adminOnly: false },
      { path: "ai", label: "AI categorization", adminOnly: true },
    ],
  },
  {
    path: "payees",
    label: "Payees",
    description: "Correct a shared name on transactions and schedules.",
    group: "finances",
    adminOnly: false,
  },
  {
    path: "tags",
    label: "Tags",
    description: "Labels you put on transactions to find them again and add them up.",
    group: "finances",
    adminOnly: false,
  },
  {
    path: "rules",
    label: "Rules",
    description: "What Purser does on its own: link transfers, file, rename and tag transactions.",
    group: "finances",
    adminOnly: false,
    // A tab per kind of rule, like Categories' (#1488, D6), opening on
    // Categorize; each label carries the kind's live rules.
    tabs: [
      { path: "", label: "Categorize", adminOnly: false },
      { path: "rename", label: "Rename & tag", adminOnly: false },
      { path: "transfers", label: "Transfers", adminOnly: false },
    ],
  },
  {
    path: "market-data",
    label: "Market data",
    description: "Where share prices come from, and how old a price may be before it counts as stale.",
    group: "finances",
    adminOnly: false,
  },
  {
    path: "agents",
    label: "Agents & API",
    description: "Agent tools, API tokens, signed-in devices and events.",
    group: "agents",
    adminOnly: false,
    // One page had grown to six cards (#771): the tokens agents connect
    // with, the signed-in browsers and apps (#1330), and the agents' event
    // subscriptions.
    tabs: [
      { path: "", label: "Tokens", adminOnly: false },
      { path: "devices", label: "Signed-in devices", adminOnly: false },
      { path: "events", label: "Events", adminOnly: true },
      { path: "ask-before", label: "Ask me before", adminOnly: true },
      { path: "ui-integration", label: "Agent Purser UI integration", adminOnly: false },
    ],
  },
  {
    path: "account",
    label: "Your account",
    description: "Your own sign-in to Purser: change your password.",
    group: "you",
    adminOnly: false,
  },
  {
    path: "general",
    label: "General",
    description: "Time zone, automatic transfer linking, when a changed bill price alerts you, and what Needs attention counts.",
    group: "admin",
    adminOnly: true,
  },
  {
    path: "users",
    label: "Users",
    description: "Who can sign in, and whether they are an administrator or a member.",
    group: "admin",
    adminOnly: true,
  },
  {
    path: "security",
    label: "Security",
    description: "Single sign-on, how long a sign-in lasts, and the encryption key.",
    group: "admin",
    adminOnly: true,
  },
  {
    path: "audit",
    label: "Audit log",
    description: "Every change, the person or agent who made it, and when.",
    group: "admin",
    adminOnly: true,
  },
];

/** The overview's title and subtitle, also the page's when no section is open. */
export const SETTINGS_SUBTITLE = "How Purser gets your data, who and what can reach it, and how it runs.";

/** The section a /settings/... path opens, if any. */
export function settingsSection(pathname: string): SettingsSection | undefined {
  const segment = pathname.split("/")[2];
  return SETTINGS_SECTIONS.find((s) => s.path === segment);
}

/** The tab a /settings/<section>/... path opens, for a section with tabs. */
export function settingsTab(pathname: string): SettingsTab | undefined {
  const segment = pathname.split("/")[3] ?? "";
  return settingsSection(pathname)?.tabs?.find((t) => t.path === segment);
}

/** What a member sees in place of an admin-only section or tab: nothing of
 * it is read, so no admin-scoped call fails. */
function AdminOnly({ label }: { label: string }) {
  return (
    <Card role="status">
      <p className="text-sm text-muted-foreground">
        {label} is managed by an administrator. Ask an admin of this Purser to change it.
      </p>
    </Card>
  );
}

/** A section's tabs (#694), each its own URL, so a tab can be linked to and
 * a bookmark opens it. They are links, not an in-page tab widget: the
 * current one is marked aria-current="page", like the section list. A
 * member sees no admin-only tab and, sent to one, the admin-only notice.
 * `counts`, by tab path, follow a tab's label (Rules' live rules, #1488). */
export function SettingsTabs({ counts }: { counts?: Record<string, number> } = {}) {
  const isAdmin = useIsAdmin();
  const { pathname } = useLocation();
  const section = settingsSection(pathname);
  const tab = settingsTab(pathname);
  if (!section?.tabs) return <Outlet />;
  const visible = section.tabs.filter((t) => isAdmin || !t.adminOnly);

  return (
    <div className="space-y-4">
      <nav
        aria-label={section.label}
        className="-mx-3 overflow-x-auto border-b border-border px-3 sm:mx-0 sm:px-0"
      >
        <ul className="flex gap-1 whitespace-nowrap">
          {visible.map((t) => (
            <li key={t.path}>
              <NavLink
                to={`/settings/${section.path}${t.path ? `/${t.path}` : ""}`}
                end
                className={({ isActive }) =>
                  cn(
                    "-mb-px block border-b-2 border-transparent px-3 py-2 text-sm font-medium text-muted-foreground hover:text-foreground",
                    isActive && "border-primary text-foreground",
                  )
                }
              >
                {t.label}
                {counts?.[t.path] != null && (
                  <>
                    {" "}
                    <span className="ml-0.5 font-normal text-muted-foreground">{counts[t.path]}</span>
                  </>
                )}
              </NavLink>
            </li>
          ))}
        </ul>
      </nav>
      {tab?.adminOnly && !isAdmin ? <AdminOnly label={tab.label} /> : <Outlet />}
    </div>
  );
}

export function useVisibleSections(): SettingsSection[] {
  const isAdmin = useIsAdmin();
  return SETTINGS_SECTIONS.filter((s) => isAdmin || !s.adminOnly);
}

const navLinkClass = ({ isActive }: { isActive: boolean }) =>
  cn(
    "-mb-px block border-b-2 border-transparent px-3 py-2 text-sm font-medium text-muted-foreground hover:text-foreground",
    "md:mb-0 md:rounded-md md:border-b-0 md:py-1.5 md:text-foreground md:hover:bg-muted",
    isActive && "border-primary text-foreground md:bg-primary/10 md:font-semibold md:text-primary",
  );

/** Settings' own navigation (#827): the overview, then the sections in
 * their groups. From md up a column beside the page, each group under its
 * name; below md one row that scrolls sideways, so ten links never wrap
 * into a stack (the group names stay for screen readers). A group with no
 * section this session may open is left out. */
function SettingsNav({ sections }: { sections: SettingsSection[] }) {
  const groupId = useId();
  // `relative`: below md the group names are sr-only, which is absolutely
  // positioned; without a positioned nav they escape its sideways scroll and
  // the whole page scrolls sideways at phone width.
  return (
    <nav
      aria-label="Settings"
      className="relative -mx-3 overflow-x-auto border-b border-border px-3 sm:mx-0 sm:px-0 md:mx-0 md:overflow-visible md:border-b-0 md:px-0"
    >
      <ul className="flex gap-1 whitespace-nowrap md:flex-col md:gap-4 md:whitespace-normal">
        <li>
          <NavLink to="/settings" end className={navLinkClass}>
            Overview
          </NavLink>
        </li>
        {SETTINGS_GROUPS.map((group) => {
          const members = sections.filter((s) => s.group === group.key);
          if (members.length === 0) return null;
          const id = `${groupId}-${group.key}`;
          return (
            <li key={group.key}>
              <span
                id={id}
                className="sr-only md:not-sr-only md:block md:px-3 md:pb-1 md:text-xs md:font-semibold md:uppercase md:tracking-wider md:text-muted-foreground"
              >
                {group.label}
              </span>
              <ul aria-labelledby={id} className="flex gap-1 md:flex-col md:gap-0.5">
                {members.map(({ path, label }) => (
                  <li key={path}>
                    <NavLink to={`/settings/${path}`} className={navLinkClass}>
                      {label}
                    </NavLink>
                  </li>
                ))}
              </ul>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}

/** Settings: its PageHeader (the overview's, or the open section's name and
 * what it is for), then the grouped list beside the page. */
export default function SettingsLayout() {
  const isAdmin = useIsAdmin();
  const visible = useVisibleSections();
  const section = settingsSection(useLocation().pathname);
  const blocked = section?.adminOnly && !isAdmin;

  return (
    <div className="space-y-6">
      <PageHeader
        title={section?.label ?? "Settings"}
        subtitle={section?.description ?? SETTINGS_SUBTITLE}
      />
      <div className="space-y-4 md:grid md:grid-cols-[11rem_minmax(0,1fr)] md:items-start md:gap-8 md:space-y-0">
        <SettingsNav sections={visible} />
        <div className="min-w-0">
          {blocked ? <AdminOnly label={section.label} /> : <Outlet />}
        </div>
      </div>
    </div>
  );
}
