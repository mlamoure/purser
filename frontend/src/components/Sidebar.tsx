import { AgentProvider } from "../agent-ui/AgentProvider";
import { agentUiClient } from "../agent-ui/client";
import { useIsAdmin } from "../lib/useIsAdmin";
import { useEffect, useId, useRef, useState } from "react";
import type { CSSProperties, FormEvent, ReactNode } from "react";
import { Link, NavLink, useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  Bell,
  Calendar,
  ChartPie,
  ChevronRight,
  House,
  List,
  Menu as MenuIcon,
  Search as SearchIcon,
  SlidersHorizontal,
  Target,
  TrendingUp,
  Upload,
  X,
  type LucideIcon,
} from "lucide-react";
import type { components } from "../api/schema";
import { api } from "../lib/api";
import { ATTENTION_PAGE, useAttentionSummary } from "../lib/attention";
import { meQuery } from "../lib/me";
import { formatMoney, moneySign } from "../lib/money";
import { useSidebarWidth } from "../lib/sidebarWidth";
import { APPEARANCES, useAppearance } from "../lib/theme";
import { updatesQuery } from "../lib/updates";
import { cn } from "../lib/utils";
import { FavoriteMark } from "./AccountIcon";
import { groupAccounts, useAccounts, useCollapsedGroups } from "./AccountsTable";
import { Segmented } from "./Segmented";
import { SidebarResizer } from "./SidebarResizer";
import { Hint } from "./Tooltip";
import SourceFooter from "./SourceFooter";

/** The sections (#818), in the sidebar's order. URLs are the ones links
 * already point at; only the labels are new (Dashboard is Overview, Scheduled
 * transactions is Bills & income, Holdings is Investments). */
export const SECTION_LINKS: { to: string; label: string; icon: LucideIcon }[] = [
  { to: "/", label: "Overview", icon: House },
  // Its link carries what needs attention (#750): the summary's `counted`.
  { to: ATTENTION_PAGE, label: "Needs attention", icon: Bell },
  { to: "/transactions", label: "Transactions", icon: List },
  { to: "/spending", label: "Spending", icon: ChartPie },
  { to: "/schedules", label: "Bills & income", icon: Calendar },
  { to: "/budgets", label: "Budgets", icon: Target },
  { to: "/investments", label: "Investments", icon: TrendingUp },
];

/** The sidebar's bottom block: the tools around the work. */
export const TOOL_LINKS: { to: string; label: string; icon: LucideIcon }[] = [
  { to: "/import", label: "Import", icon: Upload },
  { to: "/settings", label: "Settings", icon: SlidersHorizontal },
];

/** Where this browser remembers the sidebar's collapsed account groups,
 * apart from the Dashboard's and the Accounts page's (#617). */
export const SIDEBAR_COLLAPSED_GROUPS_KEY = "purser.sidebar.collapsedGroups";

/** The number on the Needs attention link and the Menu button: none at zero
 * (or before the summary loads), and words for a screen reader, not a bare
 * number. One shared query (lib/attention.ts), refreshed by any write. */
function AttentionCount({ className }: { className?: string }) {
  const counted = useAttentionSummary().data?.counted ?? 0;
  if (!counted) return null;
  return (
    <>
      <span
        aria-hidden="true"
        className={cn(
          "inline-flex min-w-5 items-center justify-center rounded-full bg-warning-soft px-1.5 py-px text-xs font-semibold text-warning",
          className,
        )}
      >
        {counted}
      </span>
      <span className="sr-only">
        , {counted} item{counted === 1 ? "" : "s"}
      </span>
    </>
  );
}

const rowLink = (isActive: boolean) =>
  cn(
    "flex h-9 items-center gap-2.5 rounded-lg px-2.5 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
    isActive ? "bg-primary/10 font-semibold text-primary" : "font-medium text-foreground hover:bg-muted",
  );

function IconLink({ to, label, icon: Icon, children }: { to: string; label: string; icon: LucideIcon; children?: ReactNode }) {
  return (
    // NavLink marks the current page with aria-current="page"; "/" must match
    // exactly or Overview would stay current everywhere, while /settings
    // stays current on its sub-pages.
    <NavLink to={to} end={to === "/"} className={({ isActive }) => rowLink(isActive)}>
      {({ isActive }) => (
        <>
          <Icon
            aria-hidden="true"
            strokeWidth={1.75}
            className={cn("h-[18px] w-[18px] shrink-0", !isActive && "text-muted-foreground")}
          />
          <span className="flex-1 truncate">{label}</span>
          {children}
        </>
      )}
    </NavLink>
  );
}

type AccountsQuery = ReturnType<typeof useAccounts>;

/** One account in the sidebar: its name and balance, a link to its page. */
function AccountLink({ account: a }: { account: components["schemas"]["AccountOut"] }) {
  return (
    <li>
      <NavLink
        to={`/accounts/${a.id}`}
        className={({ isActive }) =>
          cn(
            "flex items-center justify-between gap-2 rounded-md px-2.5 py-1.5 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
            isActive ? "bg-primary/10 font-semibold text-primary" : "text-foreground hover:bg-muted",
          )
        }
      >
        <span className="flex min-w-0 items-center gap-1.5">
          {a.favorite_at && <FavoriteMark />}
          <span className="truncate">{a.name}</span>
        </span>
        <span className="sr-only">,</span>{" "}
        <span className={cn("shrink-0", moneySign(a.balance) < 0 && "text-destructive")}>
          {formatMoney(a.balance, { currency: a.currency })}
        </span>
      </NavLink>
    </li>
  );
}

/** Every visible account under the Dashboard's groups (#593), each a link to
 * its register. Hidden and closed accounts are left out (useAccounts' default
 * reads neither). A group's header folds it; the subtotal stays in view. */
function AccountsList({
  accounts,
  collapsed,
  onToggleGroup,
}: {
  accounts: AccountsQuery;
  collapsed: ReadonlySet<string>;
  onToggleGroup: (key: string) => void;
}) {
  const id = useId();
  const groups = groupAccounts(accounts.data ?? []);
  return (
    <section aria-labelledby={`${id}-heading`} className="flex flex-col gap-3 border-t border-border pt-4">
      <div className="flex items-baseline justify-between gap-2 px-2.5">
        <h2 id={`${id}-heading`} className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
          Accounts
        </h2>
        <NavLink
          to="/accounts"
          end
          className={({ isActive }) =>
            cn("text-xs font-medium text-primary hover:underline", isActive && "font-semibold")
          }
        >
          All accounts
        </NavLink>
      </div>
      {accounts.error ? (
        <p className="px-2.5 text-xs text-destructive">Could not load the accounts.</p>
      ) : accounts.data && groups.length === 0 ? (
        <p className="px-2.5 text-xs text-muted-foreground">No accounts yet.</p>
      ) : (
        groups.map((g) => {
          const open = !collapsed.has(g.key);
          const listId = `${id}-${g.key}`;
          return (
            <div key={g.key} className="flex flex-col gap-0.5">
              <button
                type="button"
                aria-expanded={open}
                aria-controls={listId}
                onClick={() => onToggleGroup(g.key)}
                className="flex items-center justify-between gap-2 rounded-md px-2.5 py-0.5 text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <span className="flex min-w-0 items-center gap-1">
                  <ChevronRight
                    aria-hidden="true"
                    className={cn("h-3.5 w-3.5 shrink-0 transition-transform duration-200", open && "rotate-90")}
                  />
                  <span className="truncate">{g.label}</span>
                </span>
                {/* A pause between the name and the figure for a screen reader. */}
                <span className="sr-only">,</span>{" "}
                <span className="shrink-0">
                  {g.subtotal == null ? "Mixed currencies" : formatMoney(g.subtotal, { currency: g.currency })}
                </span>
              </button>
              {open && (
                <ul id={listId} aria-label={g.label} className="flex flex-col gap-0.5">
                  {g.subgroups
                    ? g.subgroups.map((sub) => (
                        <li key={sub.key} className="flex flex-col gap-0.5 pt-1">
                          <p className="flex items-center justify-between gap-2 px-2.5 pl-7 text-[11px] font-medium text-muted-foreground">
                            <span className="truncate">{sub.label}</span>
                            <span className="sr-only">,</span>{" "}
                            <span className="shrink-0">
                              {sub.subtotal == null ? "Mixed currencies" : formatMoney(sub.subtotal, { currency: sub.currency })}
                            </span>
                          </p>
                          <ul aria-label={sub.label} className="flex flex-col gap-0.5">
                            {sub.rows.map((a) => <AccountLink key={a.id} account={a} />)}
                          </ul>
                        </li>
                      ))
                    : g.rows.map((a) => <AccountLink key={a.id} account={a} />)}
                </ul>
              )}
            </div>
          );
        })
      )}
    </section>
  );
}

/** The search box: a query goes to Transactions, which searches every
 * account with the register's syntax (#141). */
function SidebarSearch({ onSearched }: { onSearched?: () => void }) {
  const navigate = useNavigate();
  const [text, setText] = useState("");
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const q = text.trim();
    navigate({ pathname: "/transactions", search: q ? `?${new URLSearchParams({ q })}` : "" });
    setText("");
    onSearched?.();
  };
  return (
    <form role="search" onSubmit={submit} className="relative">
      <SearchIcon
        aria-hidden="true"
        className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground"
      />
      <input
        type="search"
        aria-label="Search every account"
        placeholder="Search every account"
        value={text}
        onChange={(e) => setText(e.target.value)}
        className="h-[34px] w-full rounded-lg border border-border bg-background pl-8 pr-2.5 text-[13px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      />
    </form>
  );
}

/** The signed-in email (it opens Settings, Your account, #1556), the
 * appearance switch and Log out. */
function SessionBlock() {
  // App loaded the session before any page renders; read it, never refetch.
  const me = useQuery({ ...meQuery, enabled: false });
  const [appearance, setAppearance] = useAppearance();
  const isAdmin = useIsAdmin();
  const canReadUpdates = isAdmin && !me.data?.inert;
  const updates = useQuery({ ...updatesQuery, enabled: canReadUpdates, retry: false });
  const available = canReadUpdates && updates.isSuccess ? updates.data?.available : null;
  const email = me.data?.user?.email;
  const version = me.data?.purser_version;
  return (
    <div className="flex flex-col gap-2 px-2.5 pt-2 text-xs text-muted-foreground">
      {email && (
        // Cut off when long: the Hint shows it whole, with what the link opens.
        <Hint text={`Your account: ${email}`} side="right">
          <Link
            to="/settings/account"
            className="truncate rounded-sm hover:text-foreground hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {email}
          </Link>
        </Hint>
      )}
      <div className="flex items-center justify-between gap-2">
        <Segmented label="Appearance" options={APPEARANCES} value={appearance} onChange={setAppearance} />
        <button
          type="button"
          className="rounded font-medium text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          onClick={async () => {
            await api.POST("/auth/logout");
            window.location.href = "/login";
          }}
        >
          Log out
        </button>
      </div>
      {version && (
        <p className="flex flex-wrap items-baseline gap-x-1 text-[0.6875rem]">
          <span className="whitespace-nowrap">Purser {version}</span>
          {available && (
            <span className="inline-flex items-baseline gap-1 whitespace-nowrap">
              <span aria-hidden="true">•</span>
              <a
                href={available.url}
                target="_blank"
                rel="noopener noreferrer"
                className="rounded-sm underline underline-offset-2 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {available.version} available
              </a>
            </span>
          )}
        </p>
      )}
    </div>
  );
}

type SidebarProps = {
  accounts: AccountsQuery;
  collapsed: ReadonlySet<string>;
  onToggleGroup: (key: string) => void;
  /** Called after a search is submitted (the drawer closes). */
  onSearched?: () => void;
  /** Beside the wordmark (the drawer's Close button). */
  corner?: ReactNode;
};

/** The sidebar's content (#818), the same at desktop width and in the phone
 * drawer: wordmark, search, sections, accounts, then Import, Settings and the
 * session. One navigation landmark, "Main", holds all of it. */
export function Sidebar({ accounts, collapsed, onToggleGroup, onSearched, corner }: SidebarProps) {
  return (
    <nav aria-label="Main" className="flex h-full flex-col px-3.5 py-5">
      <div className="flex flex-col gap-5 pb-5">
        <div className="flex items-center justify-between gap-2 px-2">
          <span className="text-xl font-bold tracking-tight text-primary">Purser</span>
          {corner}
        </div>
        <SidebarSearch onSearched={onSearched} />
      </div>
      {/* Only the sections and the accounts scroll: with many accounts the
          wordmark, the search box and the block below (Import, Settings, the
          appearance switch, Log out) stay in view at any window height. */}
      <div className="-mx-3.5 flex min-h-0 flex-1 flex-col gap-5 overflow-y-auto px-3.5 pb-4">
        <ul className="flex flex-col gap-0.5">
          {SECTION_LINKS.map((link) => (
            <li key={link.to}>
              <IconLink {...link}>{link.to === ATTENTION_PAGE && <AttentionCount />}</IconLink>
            </li>
          ))}
        </ul>
        <AccountsList accounts={accounts} collapsed={collapsed} onToggleGroup={onToggleGroup} />
      </div>
      <div className="flex flex-col gap-0.5 border-t border-border pt-3">
        <ul className="flex flex-col gap-0.5">
          {TOOL_LINKS.map((link) => (
            <li key={link.to}>
              <IconLink {...link} />
            </li>
          ))}
        </ul>
        <SessionBlock />
      </div>
    </nav>
  );
}

const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])';

/** The sidebar as a modal drawer below `lg`: focus moves in and stays in,
 * Escape and a click outside close it, and so does choosing a link. */
function Drawer({ id, onClose, children }: { id: string; onClose: () => void; children: ReactNode }) {
  const panel = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const node = panel.current;
    node?.querySelector<HTMLElement>("[data-autofocus]")?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key !== "Tab" || !node) return;
      // Keep Tab inside the dialog: wrap at either end.
      const items = [...node.querySelectorAll<HTMLElement>(FOCUSABLE)];
      if (items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      const inside = node.contains(document.activeElement);
      if (event.shiftKey && (document.activeElement === first || !inside)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || !inside)) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    // The page behind does not scroll under the open drawer.
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.removeEventListener("keydown", onKey);
      document.body.style.overflow = overflow;
    };
  }, [onClose]);

  return (
    <div className="fixed inset-0 z-40 lg:hidden">
      <div aria-hidden="true" data-testid="drawer-backdrop" className="absolute inset-0 bg-foreground/40" onClick={onClose} />
      <div
        ref={panel}
        id={id}
        role="dialog"
        aria-modal="true"
        aria-label="Menu"
        className="absolute inset-y-0 left-0 w-68 max-w-[85vw] overflow-y-auto border-r border-border bg-card shadow-xl"
        onClick={(event) => {
          // Choosing a link closes the drawer; the router does the rest.
          if ((event.target as Element).closest("a[href]")) onClose();
        }}
      >
        {children}
      </div>
    </div>
  );
}

/** The signed-in layout (#818): from `lg` a fixed sidebar, as wide as
 * the person sets it (#1557), with the page beside it at a readable measure; below `lg` a top bar whose Menu button
 * (carrying the Needs attention count) opens the sidebar as a drawer. The
 * accounts are read once here, for both. */
export function AppShell({ children }: { children: ReactNode }) {
  const isAdmin = useIsAdmin();
  const accounts = useAccounts();
  const [collapsed, toggleGroup] = useCollapsedGroups(SIDEBAR_COLLAPSED_GROUPS_KEY);
  const [open, setOpen] = useState(false);
  const menuButton = useRef<HTMLButtonElement>(null);
  const wasOpen = useRef(false);
  const drawerId = useId();
  const asideId = useId();
  const { width, max, setWidth } = useSidebarWidth();
  const close = useRef(() => setOpen(false)).current;

  // Focus returns to the Menu button when the drawer closes.
  useEffect(() => {
    if (wasOpen.current && !open) menuButton.current?.focus();
    wasOpen.current = open;
  }, [open]);

  // Widening past lg while the drawer is open would leave the page inert
  // behind a hidden drawer: close it.
  useEffect(() => {
    if (!open || typeof window.matchMedia !== "function") return;
    const wide = window.matchMedia("(min-width: 64rem)");
    const onChange = () => wide.matches && setOpen(false);
    onChange();
    wide.addEventListener("change", onChange);
    return () => wide.removeEventListener("change", onChange);
  }, [open]);

  const sidebar = { accounts, collapsed, onToggleGroup: toggleGroup };

  return (
    <div className="min-h-screen" style={{ "--sidebar-width": `${width}rem` } as CSSProperties}>
      <aside
        id={asideId}
        className="fixed inset-y-0 left-0 z-20 hidden w-(--sidebar-width) overflow-y-auto border-r border-border bg-card lg:block"
      >
        <Sidebar {...sidebar} />
      </aside>
      <SidebarResizer controls={asideId} width={width} max={max} onResize={setWidth} />

      <header
        inert={open || undefined}
        className="sticky top-0 z-30 flex items-center justify-between gap-3 border-b border-border bg-card px-4 py-3 lg:hidden"
      >
        <span className="text-lg font-bold tracking-tight text-primary">Purser</span>
        <button
          ref={menuButton}
          type="button"
          aria-haspopup="dialog"
          aria-expanded={open}
          aria-controls={open ? drawerId : undefined}
          onClick={() => setOpen(true)}
          className="inline-flex items-center gap-2 rounded-md px-3 py-1.5 text-sm font-medium text-muted-foreground hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <MenuIcon aria-hidden="true" className="h-4 w-4" />
          Menu
          {/* In the drawer, the Needs attention link is out of sight: its
              count rides on the Menu button. */}
          <AttentionCount />
        </button>
      </header>

      {open && (
        <Drawer id={drawerId} onClose={close}>
          <Sidebar
            {...sidebar}
            onSearched={close}
            corner={
              <button
                type="button"
                data-autofocus
                aria-label="Close menu"
                onClick={close}
                className="rounded-md p-1.5 text-muted-foreground hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <X aria-hidden="true" className="h-4 w-4" />
              </button>
            }
          />
        </Drawer>
      )}

      <div inert={open || undefined} className="lg:pl-(--sidebar-width)">
        <main className="min-w-0 max-w-6xl p-6 lg:p-8">
          <AgentProvider client={agentUiClient} isAdmin={isAdmin} live>{children}</AgentProvider>
        </main>
        <SourceFooter />
      </div>
    </div>
  );
}
