/* The register's table (#824), shared by the account register and the
 * Transactions page (#825): six columns — Date, Payee, Category, Amount,
 * Balance (or Account, in a list across every account) and the row menu —
 * and the state every row's decisions read: the transfer candidates, the
 * proposed matches, whether AI categorization is set up, and what this
 * session corrected or asked the AI about. */

import { useState } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api } from "../../lib/api";
import { categorizeStatusQuery, type AskResult } from "../../lib/categorize";
import { formatMoney } from "../../lib/money";
import { accountNamesQuery } from "../../lib/names";
import { Table, Th } from "../ui";
import { RegisterRow } from "./RegisterRow";

type TransactionOut = components["schemas"]["TransactionOut"];

export function RegisterTable({
  items,
  accountPath,
  currency,
  brokerageFeed = false,
  prepare,
}: {
  items: TransactionOut[];
  /** The register's account: rows are seen from it and the fifth column is
   * the running balance. Omitted, the rows come from every account: each is
   * seen from its own `account_path` and the fifth column names that
   * account, linking to its register. */
  accountPath?: string;
  /** The register account's currency (USD when unknown). */
  currency?: string | null;
  /** A brokerage register whose holdings come from the feed (#591). */
  brokerageFeed?: boolean;
  /** How a row reads before it is shown. A list read without `account` gets
   * transfers from their outgoing side with a positive amount: pass a
   * function that signs it for `account_path` (lib/transfers.ts,
   * `acrossAccountsRow`, #826 follow-up). */
  prepare?: (t: TransactionOut) => TransactionOut;
}) {
  const acrossAccounts = accountPath === undefined;
  // Posted rows recategorized here: replacement id -> the category cell
  // value it replaced, for the row's "Changed from X · Undo" (#541).
  const [corrections, setCorrections] = useState<Record<string, string>>({});
  // What the AI answered about rows asked here (#776), by the id of the row
  // that carries the answer now: a posted row's answer shows on its replacement.
  const [aiResults, setAiResults] = useState<Record<string, AskResult>>({});
  // Sending rows to the AI for categorization is offered only when a
  // provider is configured (#776, #1046).
  const aiStatus = useQuery(categorizeStatusQuery);
  const candidates = useQuery({
    queryKey: ["transfer-candidates"],
    queryFn: async () => (await api.GET("/matching/transfer-candidates")).data ?? [],
  });
  const proposed = useQuery({
    queryKey: ["proposed-matches"],
    queryFn: async () => (await api.GET("/matching/proposed")).data ?? [],
  });
  const accounts = useQuery({ ...accountNamesQuery, enabled: acrossAccounts });
  const accountByPath = new Map((accounts.data ?? []).map((a) => [a.path, a]));

  return (
    <Table className="min-w-[48rem]">
      <thead>
        <tr className="text-xs">
          <Th scope="col" className="w-20 pl-4 sm:pl-6">
            Date
          </Th>
          <Th scope="col">Payee</Th>
          <Th scope="col" className="w-[17rem]">
            Category
          </Th>
          <Th scope="col" className="w-28 text-right">
            Amount
          </Th>
          <Th scope="col" className={acrossAccounts ? "w-40 text-right" : "w-28 text-right"}>
            {acrossAccounts ? "Account" : "Balance"}
          </Th>
          <Th scope="col" className="w-24 pr-4 sm:pr-6">
            <span className="sr-only">Actions</span>
          </Th>
        </tr>
      </thead>
      <tbody>
        {items.map((raw) => {
          const t = prepare ? prepare(raw) : raw;
          const seenFrom = accountPath ?? t.account_path ?? "";
          const account = acrossAccounts ? accountByPath.get(seenFrom) : undefined;
          return (
            <RegisterRow
              key={t.id}
              t={t}
              accountPath={seenFrom}
              brokerageFeed={brokerageFeed}
              currency={acrossAccounts ? (account?.currency ?? currency) : currency}
              candidates={candidates.data ?? []}
              proposed={proposed.data ?? []}
              correctedFrom={corrections[t.id]}
              aiConfigured={aiStatus.data?.configured ?? false}
              aiResult={aiResults[t.id]}
              onAiResult={(id, result) => setAiResults((r) => ({ ...r, [id]: result }))}
              onCorrected={(id, previous) => setCorrections((c) => ({ ...c, [id]: previous }))}
              onUndone={(id) => setCorrections(({ [id]: _undone, ...rest }) => rest)}
              fifth={
                acrossAccounts ? (
                  account ? (
                    <Link to={`/accounts/${account.id}`} className="text-foreground hover:underline">
                      {account.name}
                    </Link>
                  ) : null
                ) : t.balance != null ? (
                  // A row with no running balance (an expected row, a hand
                  // entry waiting for its bank row) shows no figure.
                  formatMoney(t.balance, { currency })
                ) : null
              }
            />
          );
        })}
      </tbody>
    </Table>
  );
}
