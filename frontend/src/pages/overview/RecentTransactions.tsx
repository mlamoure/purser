import { useMemo } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { formatMoney, moneySign } from "../../lib/money";
import { accountNamesQuery, usePathNames } from "../../lib/names";
import { acrossAccountsRow } from "../../lib/transfers";
import { cn } from "../../lib/utils";
import { Badge, Card, Table, Td, Th } from "../../components/ui";
import { QueryState } from "../../components/QueryState";
import { shortDay } from "./format";

type TransactionOut = components["schemas"]["TransactionOut"];

/** Rows the card lists. */
const SHOWN = 8;

/** The eight newest pending and posted transactions across every account
 * (#826), each linking to its register at that row. */
export function RecentTransactions() {
  const names = usePathNames();
  const accounts = useQuery(accountNamesQuery);
  const accountIds = useMemo(
    () => new Map((accounts.data ?? []).map((a) => [a.path, a.id])),
    [accounts.data],
  );
  const recent = useQuery({
    queryKey: ["transactions", "recent", "overview"],
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions", {
        params: { query: { status: ["pending", "posted"], limit: SHOWN } },
      });
      if (error) throw new Error(errorDetail(error));
      return data?.items ?? [];
    },
  });

  const category = (t: TransactionOut, transfer: string | null) => {
    if (transfer) return transfer;
    if (t.split_lines) return `Split (${t.split_lines})`;
    return t.category_path ? names(t.category_path) : null;
  };

  return (
    <Card role="region" aria-label="Recent transactions" className="space-y-3">
      <div className="flex items-baseline justify-between gap-2">
        <h2 className="text-base font-semibold">Recent transactions</h2>
        <Link to="/transactions" className="text-sm font-medium text-primary hover:underline">
          All transactions
        </Link>
      </div>
      <QueryState
        query={recent}
        what="recent transactions"
        empty="No transactions yet. Connect a bank feed or import a file to see them here."
      >
        {(rows) => (
          <Table className="min-w-[36rem]">
            <thead>
              <tr>
                <Th className="pl-0">Date</Th>
                <Th>Payee</Th>
                <Th>Category</Th>
                <Th>Account</Th>
                <Th className="pr-0 text-right">Amount</Th>
              </tr>
            </thead>
            <tbody>
              {rows.map((t) => {
                const accountId = t.account_path ? accountIds.get(t.account_path) : undefined;
                const payee = t.payee || t.description || "—";
                // Read without an account: a transfer shows from its outgoing side.
                const view = acrossAccountsRow(t, names);
                const amount = view.amount;
                const cat = category(t, view.transfer);
                return (
                  <tr key={t.id} className="border-b border-border last:border-0">
                    <Td className="whitespace-nowrap pl-0 text-muted-foreground">{shortDay(t.date)}</Td>
                    <Td>
                      {accountId ? (
                        <Link
                          to={`/accounts/${accountId}?transaction=${t.id}`}
                          className="font-medium hover:underline"
                        >
                          {payee}
                        </Link>
                      ) : (
                        payee
                      )}
                    </Td>
                    <Td>
                      <span className="flex flex-wrap items-center gap-1.5">
                        {cat && <span>{cat}</span>}
                        {t.needs_review && <Badge variant="amber">Needs review</Badge>}
                        {!cat && !t.needs_review && "—"}
                      </span>
                    </Td>
                    <Td className="text-muted-foreground">{names(t.account_path)}</Td>
                    <Td
                      className={cn(
                        "whitespace-nowrap pr-0 text-right font-medium",
                        moneySign(amount) > 0 && "text-success",
                      )}
                    >
                      {formatMoney(amount, { signDisplay: moneySign(amount) > 0 ? "always" : "auto" })}
                      {t.status === "pending" && <Badge className="ml-2">Pending</Badge>}
                    </Td>
                  </tr>
                );
              })}
            </tbody>
          </Table>
        )}
      </QueryState>
    </Card>
  );
}
