import { Link, Navigate, useSearchParams } from "react-router-dom";
import { Card, CardTitle } from "../components/ui";
import { PageHeader } from "../components/PageHeader";
import { GroupedAccountsTable, NO_ACCOUNTS, useAccounts } from "../components/AccountsTable";
import { QueryState } from "../components/QueryState";
import NeedsAttention from "../components/NeedsAttention";
import { attentionRedirect } from "../components/attentionLink";
import FirstRunChecklist, { NewBankAccounts } from "../components/FirstRunChecklist";
import { useIsAdmin } from "../lib/useIsAdmin";
import { longDate } from "./overview/format";
import { useSettledToday } from "../lib/clock";
import { NetWorthCard } from "./overview/NetWorthCard";
import { SpendingCard } from "./overview/SpendingCard";
import { ComingUpCard } from "./overview/ComingUpCard";
import { RecentTransactions } from "./overview/RecentTransactions";
import { SyncStatus } from "./overview/SyncStatus";

/** A Needs attention link that lands on the Dashboard (#719, #750) forwards
 * before anything is read: to a register, or to the Needs attention page. */
export default function Dashboard() {
  const [params] = useSearchParams();
  const forward = attentionRedirect(params);
  return forward ? <Navigate replace to={forward} /> : <DashboardPage />;
}

/** The Overview (#826): net worth, what needs attention, this month's
 * spending, what is coming up and the newest transactions. */
function DashboardPage() {
  const isAdmin = useIsAdmin();
  const today = useSettledToday();
  const accounts = useAccounts();

  return (
    <div className="space-y-6">
      <PageHeader title="Overview" subtitle={today ? longDate(today) : undefined} actions={<SyncStatus />} />
      {isAdmin && <FirstRunChecklist />}
      <NetWorthCard />

      {isAdmin && <NewBankAccounts />}
      <NeedsAttention />

      <div className="grid grid-cols-1 gap-6 md:grid-cols-2">
        <SpendingCard />
        <ComingUpCard />
      </div>

      <RecentTransactions />

      {/* From lg up the sidebar lists every account; below it the sidebar is
          a drawer, so the grouped summary stays on the page. */}
      <Card className="lg:hidden" data-testid="overview-accounts">
        <div className="mb-4 flex items-center justify-between">
          <CardTitle className="mb-0">Accounts</CardTitle>
          <Link to="/accounts" className="text-sm font-medium text-primary hover:underline">
            All accounts
          </Link>
        </div>
        {/* A compact summary (#542), grouped by kind with subtotals (#593):
            the Accounts page has types, paths and the hidden/closed toggles. */}
        <QueryState query={accounts} what="accounts" empty={NO_ACCOUNTS}>
          {(rows) => <GroupedAccountsTable rows={rows} />}
        </QueryState>
      </Card>
    </div>
  );
}
