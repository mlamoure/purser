import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button, Card } from "../components/ui";
import { PageHeader } from "../components/PageHeader";
import { AddAssetForm } from "../components/AddAssetForm";
import { QueryState } from "../components/QueryState";
import { GroupedAccountsTable, NO_ACCOUNTS, useAccounts } from "../components/AccountsTable";
import { SyncNowButton, SyncResult, connectionsQuery, isLive, useSyncNow } from "../components/SyncNow";

/** Every account by name with its type and balance, each opening its
 * register (#542), in the Dashboard's groups with a subtotal per group
 * (#617). Hidden and closed accounts show on request, each in its own
 * type's group. "Sync now" syncs every connection that is not removed
 * (#1203). */
export default function Accounts() {
  const [showHidden, setShowHidden] = useState(false);
  const [showClosed, setShowClosed] = useState(false);
  const accounts = useAccounts({ showHidden, showClosed });
  const [adding, setAdding] = useState(false);
  const live = (useQuery(connectionsQuery).data ?? []).filter(isLive);
  const sync = useSyncNow(null);

  return (
    <div className="space-y-6">
      <div className="space-y-1">
        <PageHeader
          title="Accounts"
          actions={
            (live.length > 0 || !adding) && (
              <>
                {live.length > 0 && (
                  <SyncNowButton sync={sync} connections={live} hint="Syncs every connected account" />
                )}
                {!adding && (
                  <Button size="sm" variant="outline" onClick={() => setAdding(true)}>
                    Add asset
                  </Button>
                )}
              </>
            )
          }
        />
        <SyncResult sync={sync} className="sm:text-right" />
      </div>
      {adding && <AddAssetForm onCancel={() => setAdding(false)} />}
      <Card>
        <QueryState query={accounts} what="accounts" empty={NO_ACCOUNTS}>
          {(rows) => <GroupedAccountsTable rows={rows} variant="detailed" />}
        </QueryState>
        <div className="mt-3 flex flex-wrap gap-4">
          <label className="flex items-center gap-2 text-sm text-muted-foreground">
            <input
              type="checkbox"
              checked={showHidden}
              onChange={(e) => setShowHidden(e.target.checked)}
            />
            Show hidden
          </label>
          <label className="flex items-center gap-2 text-sm text-muted-foreground">
            <input
              type="checkbox"
              checked={showClosed}
              onChange={(e) => setShowClosed(e.target.checked)}
            />
            Show closed
          </label>
        </div>
      </Card>
    </div>
  );
}
