import type { Filters } from "../../agent-ui/types";
import { useTransactionPins } from "../../agent-ui/TransactionPins";
/* The register's table (#824), shared by the account register and the
 * Transactions page (#825): six columns — Date, Payee, Category, Amount,
 * Balance (or Account, in a list across every account) and the row menu —
 * and the state every row's decisions read: the transfer pairs a save just
 * answered (each row carries its own open transfer card, decision 417), the
 * proposed matches, whether AI categorization is set up, and what this
 * session corrected or asked the AI about. */

import { useState } from "react";
import { useSavedTransferPairs } from "../../lib/savedTransferPairs";
import { Link } from "react-router-dom";
import { Check } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { categorizeStatusQuery } from "../../lib/categorize";
import { formatMoney } from "../../lib/money";
import { accountNamesQuery } from "../../lib/names";
import { Button, ErrorText, Table, Th } from "../ui";
import type { EditReceipt } from "./EditPosted";
import { RegisterRow } from "./RegisterRow";

type TransactionOut = components["schemas"]["TransactionOut"];

export function RegisterTable({
  items,
  accountPath,
  registerAccountId,
  agentFilters,
  currency,
  brokerageFeed = false,
  noFeed = false,
  showClearing,
  editing = null,
  prepare,
}: {
  items: TransactionOut[];
  /** The register's account: rows are seen from it and the fifth column is
   * the running balance. Omitted, the rows come from every account: each is
   * seen from its own `account_path` and the fifth column names that
   * account, linking to its register. */
  accountPath?: string;
  registerAccountId?: string;
  agentFilters?: Filters;
  /** The register account's currency (USD when unknown). */
  currency?: string | null;
  /** A brokerage register whose holdings come from the feed (#591). */
  brokerageFeed?: boolean;
  /** The register's account has no bank feed: Mark paid posts an expected
   * row as entered (#1186). In a list across every account each row's own
   * account says it. */
  noFeed?: boolean;
  showClearing?: boolean;
  /** The row whose own edit form is open when the list is first shown: a
   * link's `&transaction=<id>&edit=1` (an unmatched entry's "Edit entry",
   * #1188). Only a row that offers that form opens it. */
  editing?: string | null;
  /** How a row reads before it is shown. A list read without `account` gets
   * transfers from their outgoing side with a positive amount: pass a
   * function that signs it for `account_path` (lib/transfers.ts,
   * `acrossAccountsRow`, #826 follow-up). */
  prepare?: (t: TransactionOut) => TransactionOut;
}) {
  const qc = useQueryClient();
  const pins = useTransactionPins(items.length > 0);
  const [lastEdit, setLastEdit] = useState<EditReceipt>();
  const undo = useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.POST("/transactions/edits/{edit_id}/undo", {
        params: { path: { edit_id: id } },
      });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: () => { setLastEdit(undefined); qc.invalidateQueries(); },
  });
  const acrossAccounts = accountPath === undefined;
  const clearing = showClearing ?? acrossAccounts;
  // Sending rows to the AI for categorization is offered only when a
  // provider is configured (#776, #1046).
  const aiStatus = useQuery(categorizeStatusQuery);
  // A row shows its own open transfer card (`transfer_card`, #1491); the
  // pairs a save answered show on the saved row at once (decision 242)
  // until its card exists. Nothing reads the whole candidate list here.
  const saved = useSavedTransferPairs();
  const proposed = useQuery({
    queryKey: ["proposed-matches"],
    queryFn: async () => (await api.GET("/matching/proposed")).data ?? [],
  });
  const accounts = useQuery({ ...accountNamesQuery, enabled: acrossAccounts });
  const accountByPath = new Map((accounts.data ?? []).map((a) => [a.path, a]));

  return (
    <>
    {lastEdit && <div className="flex flex-wrap items-center gap-2 px-4 text-sm" role="status">
      Transaction edit saved.
      <Button size="sm" variant="ghost" disabled={undo.isPending}
        onClick={() => undo.mutate(lastEdit.edit_id)}>Undo edit</Button>
      {undo.error && <ErrorText>{undo.error.message}</ErrorText>}
    </div>}
    <div className="@container">
    <Table className="min-w-[48rem]">
      <thead>
        <tr className="text-xs">
          {clearing && (
            <Th scope="col" className="w-12 pl-4 pr-0 sm:pl-6">
              <Check aria-hidden size={14} className="text-muted-foreground" />
              <span className="sr-only">Cleared</span>
            </Th>
          )}
          <Th scope="col" className={clearing ? "w-20" : "w-20 pl-4 sm:pl-6"}>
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
              showClearing={clearing}
              accountPath={seenFrom}
              registerAccountId={registerAccountId}
              threadPin={pins?.get(t.id)?.id}
              agentFilters={agentFilters}
              brokerageFeed={brokerageFeed}
              noFeed={acrossAccounts ? !!account && !account.connection_id : noFeed}
              startEditing={editing === t.id}
              currency={acrossAccounts ? (account?.currency ?? currency) : currency}
              savedPairs={saved}
              proposed={proposed.data ?? []}
              aiConfigured={aiStatus.data?.configured ?? false}
              onEditApplied={(receipt) => { undo.reset(); setLastEdit(receipt); }}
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
    </div>
    </>
  );
}
