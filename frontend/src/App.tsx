import { useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { api, setOnUnauthorized } from "./lib/api";
import { meQuery } from "./lib/me";
import { useDocumentTitle } from "./lib/useDocumentTitle";
import { ATTENTION_PAGE, useAttentionFollowsMutations } from "./lib/attention";
import SourceFooter from "./components/SourceFooter";
import { AppShell } from "./components/Sidebar";
import Login from "./pages/Login";
import Authorize from "./pages/Authorize";
import ResetPassword from "./pages/ResetPassword";
import Wizard from "./pages/Wizard";
import Dashboard from "./pages/Dashboard";
import NeedsAttentionPage from "./pages/NeedsAttention";
import Accounts from "./pages/Accounts";
import AccountRegister from "./pages/AccountRegister";
import Transactions from "./pages/Transactions";
import Spending from "./pages/Spending";
import Schedules from "./pages/Schedules";
import Budgets from "./pages/Budgets";
import ImportPage from "./pages/ImportPage";
import Selection from "./pages/Selection";
import SettingsLayout, {
  SettingsTabs,
  settingsSection,
  settingsTab,
} from "./pages/settings/Layout";
import SettingsOverview from "./pages/settings/Overview";
import General from "./pages/settings/General";
import Connections from "./pages/settings/Connections";
import Categories from "./pages/settings/Categories";
import Payees from "./pages/settings/Payees";
import Tags from "./pages/settings/Tags";
import Rules, { RulesTabs } from "./pages/settings/Rules";
import AiCategorization from "./pages/settings/AiCategorization";
import MarketData from "./pages/settings/MarketData";
import Investments from "./pages/Investments";
import Holding from "./pages/Holding";
import AgentsApi from "./pages/settings/AgentsApi";
import AgentUiIntegration from "./pages/settings/AgentUiIntegration";
import AskBefore from "./pages/settings/AskBefore";
import Events from "./pages/settings/Events";
import SignedInDevices from "./pages/settings/SignedInDevices";
import Security from "./pages/settings/Security";
import YourAccount from "./pages/settings/YourAccount";
import Users from "./pages/settings/Users";
import AuditLog from "./pages/settings/AuditLog";

// Browser-tab names, the sidebar's labels (#818). Account registers name
// their own tab after the account (AccountRegister), so only the list at
// exactly /accounts is named here.
const PAGE_TITLES: [string, string][] = [
  [ATTENTION_PAGE, "Needs attention"],
  ["/transactions", "Transactions"],
  ["/spending", "Spending"],
  ["/investments", "Investments"],
  ["/schedules", "Bills & income"],
  ["/budgets", "Budgets"],
  ["/import", "Import"],
  ["/selection", "Selected transactions"],
  ["/authorize", "Sign in an app"],
];

export function pageTitle(pathname: string): string | null {
  if (pathname === "/") return "Overview";
  if (pathname === "/accounts") return "Accounts";
  if (/^\/accounts\/[^/]+\/holdings\/[^/]+$/.test(pathname)) return "Holding";
  if (pathname === "/settings" || pathname.startsWith("/settings/")) {
    const section = settingsSection(pathname);
    if (!section) return "Settings";
    // A tab other than the section's own page names itself first (#694).
    const tab = settingsTab(pathname);
    return tab?.path
      ? `${tab.label} · ${section.label} · Settings`
      : `${section.label} · Settings`;
  }
  const hit = PAGE_TITLES.find(([prefix]) => pathname === prefix || pathname.startsWith(`${prefix}/`));
  return hit ? hit[1] : null;
}

/** Where each pre-#542 route lives now. Bookmarks and links already sent
 * (an agent's, the docs') keep working, with their query string: an audit
 * log link carries its filters. */
const MOVED_ROUTES: [string, string][] = [
  ["/config", "/settings"],
  ["/config/simplefin", "/settings/connections"],
  ["/config/categories", "/settings/categories"],
  ["/config/rules", "/settings/rules"],
  ["/config/prices", "/settings/market-data"],
  // Settings, Prices was renamed Market data (#678).
  ["/settings/prices", "/settings/market-data"],
  // Rules were a tab of Settings, Categories (#694) until they got a
  // section of their own (decision 241).
  ["/settings/categories/rules", "/settings/rules"],
  ["/config/settings", "/settings/general"],
  // Advanced's one card, the Needs attention window, moved to General (#1066).
  ["/settings/advanced", "/settings/general"],
  ["/connections", "/settings/connections"],
  ["/tokens", "/settings/agents"],
  // Sign-ins became Signed-in devices (#1330).
  ["/settings/agents/sign-ins", "/settings/agents/devices"],
  ["/users", "/settings/users"],
  ["/audit", "/settings/audit"],
  // The review queue dissolved into the registers (issue #112).
  ["/review", "/"],
  // Search across every account became Transactions (#818).
  ["/search", "/transactions"],
  // Holdings became the Investments page, with tabs (#1343).
  ["/holdings", "/investments"],
];

function Moved({ to }: { to: string }) {
  const { search, hash } = useLocation();
  return <Navigate to={{ pathname: to, search, hash }} replace />;
}

export default function App() {
  const queryClient = useQueryClient();
  // Mid-session expiry (#220): any non-/auth 401 invalidates the session
  // query (its key from meQuery, never spelled out here), so the !me.data
  // gate below takes over and shows the login page.
  useEffect(() => {
    setOnUnauthorized(() => queryClient.invalidateQueries({ queryKey: meQuery.queryKey }));
    return () => setOnUnauthorized(null);
  }, [queryClient]);
  // The Needs attention count follows every write (#750).
  useAttentionFollowsMutations();
  const setup = useQuery({
    queryKey: ["setup-status"],
    queryFn: async () => (await api.GET("/auth/setup/status")).data,
  });
  const me = useQuery({ ...meQuery, enabled: setup.data?.setup_needed === false });
  const location = useLocation();
  useDocumentTitle(
    setup.isLoading || me.isLoading
      ? null
      : setup.data?.setup_needed
        ? "Setup"
        : location.pathname === "/reset-password"
          ? "Set your password"
          : !me.data
            ? "Sign in"
            : pageTitle(location.pathname),
  );

  if (setup.isLoading) return <div className="p-10 text-muted-foreground">Loading…</div>;
  if (setup.data?.setup_needed) {
    return (
      <>
        <Wizard />
        <SourceFooter />
      </>
    );
  }
  if (me.isLoading) return <div className="p-10 text-muted-foreground">Loading…</div>;
  // The page a one-time code is used on (#1556) opens in any browser, signed
  // in or not: whoever opens the address they were given must see the form.
  const resetting = location.pathname === "/reset-password";
  if (!me.data || resetting) {
    // The sign-in page fills the viewport; the footer sits in its empty bottom.
    return (
      <div className="relative">
        {resetting ? (
          <ResetPassword signedInAs={(me.data as { user?: { email?: string } } | null)?.user?.email} />
        ) : (
          <Login onLogin={() => me.refetch()} />
        )}
        <SourceFooter className="absolute inset-x-0 bottom-0" />
      </div>
    );
  }

  // A native client's sign-in (#1330): its consent line stands alone, outside
  // the app's shell, once the person is signed in.
  if (location.pathname === "/authorize") {
    return <Authorize onSignOut={() => me.refetch()} />;
  }

  return (
    <AppShell>
      {me.data.inert === true && (
        // A copy started with PURSER_INERT (#813, decision 200): the session
        // read already carries it, so the banner costs no request.
        <p role="status" className="mb-4 rounded-md border border-warning/40 bg-warning-soft px-3 py-2 text-sm text-foreground">
          This copy is inert: no bank syncs and no outbound calls
        </p>
      )}
      <Routes>
        <Route path="/" element={<Dashboard />} />
        <Route path={ATTENTION_PAGE} element={<NeedsAttentionPage />} />
        <Route path="/accounts" element={<Accounts />} />
        <Route path="/accounts/:accountId" element={<AccountRegister />} />
        <Route path="/accounts/:accountId/holdings/:symbol" element={<Holding />} />
        <Route path="/investments" element={<Investments />} />
        <Route path="/transactions" element={<Transactions />} />
        <Route path="/spending" element={<Spending />} />
        <Route path="/schedules" element={<Schedules />} />
        <Route path="/budgets" element={<Budgets />} />
        <Route path="/import" element={<ImportPage />} />
        <Route path="/selection" element={<Selection />} />
        <Route path="/settings" element={<SettingsLayout />}>
          <Route index element={<SettingsOverview />} />
          <Route path="general" element={<General />} />
          <Route path="connections" element={<Connections />} />
          <Route path="categories" element={<SettingsTabs />}>
            <Route index element={<Categories />} />
            <Route path="ai" element={<AiCategorization />} />
          </Route>
          <Route path="payees" element={<Payees />} />
          <Route path="tags" element={<Tags />} />
          <Route path="rules" element={<RulesTabs />}>
            <Route index element={<Rules kind="categorize" />} />
            <Route path="rename" element={<Rules kind="rename" />} />
            <Route path="transfers" element={<Rules kind="transfer_link" />} />
          </Route>
          <Route path="market-data" element={<MarketData />} />
          <Route path="agents" element={<SettingsTabs />}>
            <Route index element={<AgentsApi />} />
            <Route path="devices" element={<SignedInDevices />} />
            <Route path="events" element={<Events />} />
            <Route path="ask-before" element={<AskBefore />} />
            <Route path="ui-integration" element={<AgentUiIntegration />} />
          </Route>
          <Route path="account" element={<YourAccount />} />
          <Route path="security" element={<Security />} />
          <Route path="users" element={<Users />} />
          <Route path="audit" element={<AuditLog />} />
        </Route>
        {MOVED_ROUTES.map(([from, to]) => (
          <Route key={from} path={from} element={<Moved to={to} />} />
        ))}
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </AppShell>
  );
}
