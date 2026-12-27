import type { Filters } from "../../agent-ui/types";
import { useTransactionPins } from "../../agent-ui/TransactionPins";
/* The register's table (#824), shared by the account register and the
 * Transactions page (#825): six columns — Date, Payee, Category, Amount,
 * Balance (or Account, in a list across every account) and the row menu —
 * and the state every row's decisions read: the transfer pairs a save just
 * answered (each row carries its own open transfer card, decision 417), the
 * proposed matches, whether AI categorization is set up, and what this
 * session corrected or asked the AI about. */

import { useRef, useState, type ReactNode } from "react";
import { useSavedTransferPairs } from "../../lib/savedTransferPairs";
import { Link } from "react-router-dom";
import { ArrowDown, ArrowUp, Check } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { categorizeStatusQuery } from "../../lib/categorize";
import { formatMoney, moneySign } from "../../lib/money";
import { accountNamesQuery } from "../../lib/names";
import type { SortKey, SortOrder } from "../../lib/registerSort";
import { cn } from "../../lib/utils";
import { Button, ErrorText, Table, Th } from "../ui";
import type { EditReceipt } from "./EditPosted";
import BankTextOffer from "../BankTextOffer";
import { type MatchedText, RegisterRow } from "./RegisterRow";
import { PageCheckbox, RowCheckbox, type RowSelection } from "./Selection";

type TransactionOut = components["schemas"]["TransactionOut"];

/** The list's order, and what a click on a header asks for (#1589). */
export type Sorting = {
  order: SortOrder;
  by: (sort: SortKey) => void;
  /** The rows shown are still those of the order before. */
  loading: boolean;
};

/** A header that sorts by its column. The button is at least 24px each way, so
 * the small ones are easy to hit, and no taller than a line of the header, so
 * its name lines up with the plain ones. The arrow of a column of figures goes
 * before its name, which keeps the name over the figures. */
function SortTh({
  sort,
  sorting,
  className,
  end = false,
  children,
}: {
  sort: SortKey;
  sorting?: Sorting;
  className?: string;
  end?: boolean;
  children: ReactNode;
}) {
  if (!sorting) return <Th scope="col" className={className}>{children}</Th>;
  const { sort: sorted, direction } = sorting.order;
  const Arrow = direction === "asc" ? ArrowUp : ArrowDown;
  return (
    <Th
      scope="col"
      className={className}
      aria-sort={sorted !== sort ? undefined : direction === "asc" ? "ascending" : "descending"}
    >
      <button
        type="button"
        className={cn(
          "-my-1 flex min-h-6 min-w-6 items-center gap-0.5 rounded-sm font-medium hover:text-foreground",
          // The arrow may use the cell's own padding, so no column grows.
          end ? "ml-auto flex-row-reverse" : "-mr-1",
          sorted === sort && "text-foreground",
        )}
        onClick={() => sorting.by(sort)}
      >
        {children}
        {sorted === sort && <Arrow aria-hidden="true" size={12} className="shrink-0" />}
      </button>
    </Th>
  );
}

export function RegisterTable({
  items,
  upcomingBalances,
  accountPath,
  registerAccountId,
  agentFilters,
  currency,
  brokerageFeed = false,
  noFeed = false,
  showClearing,
  editing = null,
  prepare,
  selection,
  outside,
  sorting,
}: {
  items: TransactionOut[];
  upcomingBalances?: ReadonlyMap<string, string>;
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
  /** Select mode (#1590): a checkbox column comes first. */
  selection?: RowSelection;
  /** A row shown above the list that is not one of the view's: it has no
   * checkbox, so what is ticked is what Select All could take. */
  outside?: string;
  sorting?: Sorting;
}) {
  const qc = useQueryClient();
  const pins = useTransactionPins(items.length > 0);
  const [lastEdit, setLastEdit] = useState<EditReceipt>();
  // The last match a person made here: the bank text to offer its schedule
  // shows under the bank's row, or above the list when that is not in view.
  const [matched, setMatched] = useState<MatchedText>();
  const offer = matched?.answer?.offer && (
    <BankTextOffer key={matched.posted_id} answer={matched.answer} label={matched.label} />
  );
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
  // The balance after a row in date order says nothing beside another order.
  const inDateOrder = !sorting || (sorting.order.sort === "date" && !sorting.loading);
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
  // The rows read the same list for their names, so this is no extra request.
  const accounts = useQuery(accountNamesQuery);
  const accountByPath = new Map((accounts.data ?? []).map((a) => [a.path, a]));
  // Shift-click ticks every row from the last one ticked to this one.
  const rows = items.map((t) => t.id).filter((id) => id !== outside);
  const lastTicked = useRef<string>(undefined);
  const tick = (id: string, checked: boolean, extend: boolean) => {
    const last = lastTicked.current;
    const from = extend && last !== undefined && selection?.has(last) ? rows.indexOf(last) : -1;
    const at = rows.indexOf(id);
    selection?.set(from < 0 ? [id] : rows.slice(Math.min(from, at), Math.max(from, at) + 1), checked);
    if (checked) lastTicked.current = id;
  };

  return (
    <>
    {lastEdit && <div className="flex flex-wrap items-center gap-2 px-4 text-sm" role="status">
      Transaction edit saved.
      <Button size="sm" variant="ghost" disabled={undo.isPending}
        onClick={() => undo.mutate(lastEdit.edit_id)}>Undo edit</Button>
      {undo.error && <ErrorText>{undo.error.message}</ErrorText>}
    </div>}
    {offer && !items.some((t) => t.id === matched?.posted_id) && <div className="px-4 pb-2 sm:px-6">{offer}</div>}
    <div className="@container">
    <Table className="min-w-[48rem]" aria-busy={sorting?.loading || undefined}>
      <thead>
        <tr className="text-xs">
          {selection && (
            <Th scope="col" className="w-10 pl-4 pr-0 sm:pl-6">
              <PageCheckbox selection={selection} rows={rows} />
            </Th>
          )}
          {clearing && (
            <SortTh sort="cleared" sorting={sorting} className={selection ? "w-10 pr-0" : "w-12 pl-4 pr-0 sm:pl-6"}>
              <Check aria-hidden size={14} className="text-muted-foreground" />
              <span className="sr-only">Cleared</span>
            </SortTh>
          )}
          <SortTh sort="date" sorting={sorting} className={clearing || selection ? "w-20" : "w-20 pl-4 sm:pl-6"}>
            Date
          </SortTh>
          <SortTh sort="payee" sorting={sorting}>Payee</SortTh>
          <SortTh sort="category" sorting={sorting} className="w-[17rem]">
            Category
          </SortTh>
          <SortTh sort="amount" sorting={sorting} className="w-28 text-right" end>
            Amount
          </SortTh>
          <Th scope="col" className={acrossAccounts ? "w-40 text-right" : "w-28 text-right"}>
            {acrossAccounts ? "Account" : "Balance"}
          </Th>
          <Th scope="col" className="w-24 pr-4 sm:pr-6">
            <span className="sr-only">Actions</span>
          </Th>
        </tr>
      </thead>
      <tbody className={cn("transition-opacity", sorting?.loading && "opacity-50")}>
        {items.map((raw) => {
          const t = prepare ? prepare(raw) : raw;
          const projected = upcomingBalances?.get(t.id);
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
              otherSideFed={!!accountByPath.get(t.transfer_account_path ?? "")?.connection_id}
              startEditing={editing === t.id}
              currency={acrossAccounts ? (account?.currency ?? currency) : currency}
              savedPairs={saved}
              proposed={proposed.data ?? []}
              aiConfigured={aiStatus.data?.configured ?? false}
              onMatched={setMatched}
              notice={t.id === matched?.posted_id ? offer : undefined}
              onEditApplied={(receipt) => { undo.reset(); setLastEdit(receipt); }}
              lead={
                selection &&
                (t.id === outside ? null : (
                  <RowCheckbox
                    t={t}
                    currency={acrossAccounts ? (account?.currency ?? currency) : currency}
                    checked={selection.has(t.id)}
                    onChange={(checked, extend) => tick(t.id, checked, extend)}
                  />
                ))
              }
              fifth={
                acrossAccounts ? (
                  account ? (
                    <Link to={`/accounts/${account.id}`} className="text-foreground hover:underline">
                      {account.name}
                    </Link>
                  ) : null
                ) : inDateOrder && projected != null ? (
                  <span className={moneySign(projected) < 0 ? "text-destructive" : undefined}>
                    {formatMoney(projected, { currency })}
                  </span>
                ) : inDateOrder && t.balance != null ? (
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
