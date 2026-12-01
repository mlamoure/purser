import { useState } from "react";
import { Button, Card } from "../components/ui";
import { PageHeader } from "../components/PageHeader";
import { AddAssetForm } from "../components/AddAssetForm";
import { QueryState } from "../components/QueryState";
import { GroupedAccountsTable, NO_ACCOUNTS, useAccounts } from "../components/AccountsTable";

/** Every account by name with its type and balance, each opening its
 * register (#542), in the Dashboard's groups with a subtotal per group
 * (#617). Hidden and closed accounts show on request, each in its own
 * type's group. */
export default function Accounts() {
  const [showHidden, setShowHidden] = useState(false);
  const [showClosed, setShowClosed] = useState(false);
  const accounts = useAccounts({ showHidden, showClosed });
  const [adding, setAdding] = useState(false);

  return (
    <div className="space-y-6">
      <PageHeader
        title="Accounts"
        actions={
          !adding && (
            <Button size="sm" variant="outline" onClick={() => setAdding(true)}>
              Add asset
            </Button>
          )
        }
      />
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
