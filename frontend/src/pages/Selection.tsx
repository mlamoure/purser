import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { api, errorDetail } from "../lib/api";
import {
  ASK_MAX,
  askAi,
  askResultText,
  askSummaryText,
  categorizeStatusQuery,
  type AskOut,
  type AskResult,
} from "../lib/categorize";
import { formatMoney, moneySign } from "../lib/money";
import { formatDate } from "../lib/dates";
import type { PathName } from "../lib/names";
import { registerRowTiming } from "../lib/registerViews";
import { Hint } from "../components/Tooltip";
import { Button, Card, ErrorText, Table, Td, Th } from "../components/ui";
import { PageHeader } from "../components/PageHeader";
import { QueryState } from "../components/QueryState";

/** This page shows accounts and categories by path, so the AI's answers do too. */
const byPath: PathName = (path) => path || "—";

/** The rows an agent showed you with MCP `present` (#437): the link carries
 * only transaction ids and a note, and the details load here, in your
 * signed-in session, without passing through the agent's model. With an AI
 * provider set up, "Send to AI for categorization" asks Purser's own model
 * about the whole selection, whether or not its rows have a category (#776,
 * #1046). */
export default function Selection() {
  const [params, setParams] = useSearchParams();
  const ids = params.getAll("id");
  const note = params.get("note");
  const qc = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  // The answers of the last ask, by the id of the row that carries each now.
  const [answers, setAnswers] = useState<{ out: AskOut; byId: Record<string, AskResult> } | null>(
    null,
  );

  const rows = useQuery({
    queryKey: ["selection", ids],
    enabled: ids.length > 0,
    queryFn: async () => {
      const { data, error } = await api.GET("/transactions/selection", {
        params: { query: { id: ids, register_view: "annotated" } },
      });
      if (error) throw new Error(errorDetail(error));
      return data;
    },
  });
  // "Send to AI for categorization" is offered only when a provider is
  // configured.
  const aiStatus = useQuery(categorizeStatusQuery);

  const ask = useMutation({
    mutationFn: () => askAi(ids.slice(0, ASK_MAX)),
    onSuccess: (out) => {
      setError(null);
      const byId: Record<string, AskResult> = {};
      for (const result of out.results) byId[result.current_id ?? result.transaction_id] = result;
      setAnswers({ out, byId });
      // A posted row that changed was replaced (it is never edited): the
      // selection follows it to the row that carries the category now.
      const replaced = new Map(
        out.results
          .filter((r) => r.current_id && r.current_id !== r.transaction_id)
          .map((r) => [r.transaction_id, r.current_id as string]),
      );
      if (replaced.size > 0) {
        const next = new URLSearchParams(params);
        next.delete("id");
        for (const id of ids) next.append("id", replaced.get(id) ?? id);
        setParams(next, { replace: true });
      }
      qc.invalidateQueries();
    },
    onError: (e) => setError(e.message),
  });

  return (
    <div className="space-y-6">
      <PageHeader title="Selected transactions" subtitle={note} />
      <Card>
        {ids.length === 0 && (
          <p className="text-sm text-muted-foreground">This link names no transactions.</p>
        )}
        {aiStatus.data?.configured && ids.length > 0 && (
          <div className="mb-4 space-y-1">
            <Hint text="Send these transactions to the AI model you set up to choose their categories, whether or not they have one. The payee, bank text and amount of each are sent to it.">
              <Button variant="outline" disabled={ask.isPending || !rows.data} onClick={() => ask.mutate()}>
                {ask.isPending ? "Sending…" : "Send to AI for categorization"}
              </Button>
            </Hint>
            {ids.length > ASK_MAX && (
              <p className="text-xs text-muted-foreground">
                The first {ASK_MAX} of these {ids.length} transactions are sent to the AI.
              </p>
            )}
            {answers && (
              <p role="status" className="text-sm">
                {askSummaryText(answers.out)}
              </p>
            )}
            <ErrorText>{error}</ErrorText>
          </div>
        )}
        <QueryState query={rows} what="the selected transactions">
          {(data) => (
            <Table>
              <thead>
                <tr>
                  <Th>Date</Th>
                  <Th>Account</Th>
                  <Th>Payee</Th>
                  <Th>Bank text</Th>
                  <Th>Category</Th>
                  <Th className="text-right">Amount</Th>
                </tr>
              </thead>
              <tbody>
                {data.map((t) => {
                  const answer = answers?.byId[t.id];
                  const timing = registerRowTiming(t.register_state);
                  return (
                    <Hint key={t.id} text={timing?.message} announced>
                    <tr className={timing?.shaded ? "bg-muted/35" : undefined}>
                      <Td className="whitespace-nowrap">
                        {formatDate(t.date)}
                        {t.register_state === "late" && t.schedule_id && <span className="block text-xs">Late</span>}
                      </Td>
                      <Td>{t.account_path ?? "—"}</Td>
                      <Td>
                        {t.payee ?? "—"}
                        {timing && <span className="sr-only">. {timing.message}</span>}
                      </Td>
                      <Td>{t.description ?? ""}</Td>
                      <Td>
                        {t.category_path ?? "—"}
                        {answer && (
                          <span className="mt-1 block text-xs text-muted-foreground">
                            {askResultText(
                              answer,
                              byPath,
                              moneySign(t.amount) > 0 ? "credit" : "debit",
                            )}
                          </span>
                        )}
                      </Td>
                      <Td className="text-right">{formatMoney(t.amount)}</Td>
                    </tr>
                    </Hint>
                  );
                })}
              </tbody>
            </Table>
          )}
        </QueryState>
      </Card>
    </div>
  );
}
