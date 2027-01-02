import { transactionLabel } from "../../agent-ui/labels";
import { Pickable } from "../../agent-ui/Pickable";
import { TransactionPin, useTransactionPins } from "../../agent-ui/TransactionPins";
import { useMemo } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { useLedgerToday } from "../../lib/clock";
import { formatMoney, moneySign } from "../../lib/money";
import { accountNamesQuery, usePathNames } from "../../lib/names";
import { splitCard, splitSummary, type SplitCardData } from "../../lib/splits";
import { acrossAccountsRow, transferSecondLine } from "../../lib/transfers";
import { cn } from "../../lib/utils";
import { Badge, Card, Table, Td, Th } from "../../components/ui";
import { EstimatedAmount } from "../../components/EstimatedAmount";
import { QueryState } from "../../components/QueryState";
import { SplitCardBody } from "../../components/SplitCard";
import { DetailCard } from "../../components/Tooltip";
import { ScheduleIcon } from "../../components/register/RegisterRow";
import { shortDay } from "./format";

type TransactionOut = components["schemas"]["TransactionOut"];

/** Rows the card lists. */
const SHOWN = 8;

/** The eight newest pending and posted transactions across every account
 * (#826), each linking to its register at that row. A transfer is named
 * "Transfer to <account>", its payee or memo under it (#1186). */
export function RecentTransactions() {
  const names = usePathNames();
  const today = useLedgerToday();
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
  const pins = useTransactionPins(!!recent.data?.length);

  // A split reads as its main line and the count of the others, every line
  // for screen readers (#1080), and on hover or focus the split card (#1114).
  const category = (
    t: TransactionOut,
    transfer: string | null,
    named: boolean,
  ): { text: string; lines?: string; card?: SplitCardData | null } | null => {
    // A row named by its transfer says which account there: here, what it is.
    if (transfer) return { text: named ? "Transfer" : transfer };
    if (t.split_lines) {
      const summary = splitSummary(t, names);
      return { text: summary.label, lines: summary.lines, card: splitCard(t, names) };
    }
    return t.category_path ? { text: names(t.category_path) } : null;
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
                // Read without an account: a transfer shows from its outgoing side.
                const view = acrossAccountsRow(t, names);
                const amount = view.amount;
                const amountOptions = { signDisplay: moneySign(amount) > 0 ? "always" : "auto" } as const;
                // A split keeps its payee, as in the register.
                const transferName = t.split_lines ? null : view.transfer;
                const payee = transferName ?? (t.payee || t.description || "—");
                // One line under a transfer's name: its payee and memo.
                const under = transferName ? transferSecondLine(t, transferName) : null;
                const cat = category(t, view.transfer, !!transferName);
                return (
                  <Pickable
                    key={t.id}
                    anchor={{ kind: "transaction", transaction_id: t.id }}
                    label={transactionLabel(payee, amount, t.date)}
                  >
                  <tr className="border-b border-border last:border-0">
                    <Td className="whitespace-nowrap pl-0 text-muted-foreground">{shortDay(t.date)}</Td>
                    <Td>
                      <ScheduleIcon t={t} />
                      <TransactionPin threadId={pins?.get(t.id)?.id} payee={payee} />
                      {accountId ? (
                        <Link
                          to={`/accounts/${accountId}?${t.date > today ? "status=upcoming&" : ""}transaction=${t.id}`}
                          className="font-medium hover:underline"
                        >
                          {payee}
                        </Link>
                      ) : (
                        payee
                      )}
                      {under && <span className="block text-[13px] text-muted-foreground">{under}</span>}
                    </Td>
                    <Td>
                      <span className="flex flex-wrap items-center gap-1.5">
                        {cat &&
                          (cat.card ? (
                            // Not a control here: the card has no "click to" line,
                            // and a dotted underline says the text has more.
                            <DetailCard focusable card={<SplitCardBody card={cat.card} />}>
                              <span className="cursor-default border-b border-dotted border-muted-foreground">
                                {cat.text}
                                <span className="sr-only">. Split: {cat.lines}</span>
                              </span>
                            </DetailCard>
                          ) : (
                            <span>{cat.text}</span>
                          ))}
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
                      {t.amount_estimated
                        ? <EstimatedAmount value={amount} source={t.amount_source} {...amountOptions} />
                        : formatMoney(amount, amountOptions)}
                      {t.status === "pending" && <Badge className="ml-2">Pending</Badge>}
                    </Td>
                  </tr>
                  </Pickable>
                );
              })}
            </tbody>
          </Table>
        )}
      </QueryState>
    </Card>
  );
}
