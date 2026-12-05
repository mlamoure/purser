/* AI categorization as the web app reads and uses it (#776, decision 161):
 * whether a provider is set up and where the automatic pass stands
 * (GET /categorize/status), and asking the model about transactions a person
 * chooses (POST /categorize/ask). */

import { queryOptions } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { api, errorDetail } from "./api";
import { categoryValueLabel, type MoneyDirection, type PathName } from "./names";

export type CategorizeStatus = components["schemas"]["CategorizeStatus"];
export type AskOut = components["schemas"]["AskOut"];
export type AskResult = components["schemas"]["AskResult"];

export const CATEGORIZE_STATUS_KEY = ["categorize-status"] as const;

/** GET /categorize/status (read scope, so every signed-in person can ask it):
 * one key, shared by the settings card and by the pages that offer to send
 * rows to the AI for categorization only when a provider is configured. */
export const categorizeStatusQuery = queryOptions({
  queryKey: CATEGORIZE_STATUS_KEY,
  queryFn: async (): Promise<CategorizeStatus> => {
    const { data, error } = await api.GET("/categorize/status");
    if (error) throw new Error(errorDetail(error));
    return data!;
  },
});

/** The most transactions one POST /categorize/ask takes. */
export const ASK_MAX = 100;

/** Ask the model about these transactions. Each is one request from Purser
 * to the provider; nothing here is held to the daily limit. */
export async function askAi(transactionIds: string[]): Promise<AskOut> {
  const { data, error } = await api.POST("/categorize/ask", {
    body: { transaction_ids: transactionIds, dry_run: false },
  });
  if (error) throw new Error(errorDetail(error));
  return data!;
}

const percent = (value: number | null | undefined): string | null =>
  value == null || !Number.isFinite(value) ? null : `${Math.round(value * 100)}%`;

/** One transaction's answer in a sentence, with categories and accounts by
 * name. `direction` words a transfer from the row's side. */
export function askResultText(
  result: AskResult,
  name: PathName,
  direction: MoneyDirection = "debit",
): string {
  const label = (value: string | null | undefined) => categoryValueLabel(value, name, direction);
  const sure = percent(result.confidence);
  switch (result.outcome) {
    case "changed":
      return `AI chose ${label(result.new_category)}${sure ? ` (${sure} sure)` : ""}. It was ${label(result.old_category)}.`;
    case "unchanged":
      return `AI agrees with ${label(result.category)}${sure ? ` (${sure} sure)` : ""}. Nothing changed.`;
    case "below_confidence": {
      const needed = percent(result.threshold);
      return `AI suggested ${label(result.suggested_category)} but was ${sure ?? "not"} sure${needed ? ` and needs ${needed}` : ""}. Nothing changed.`;
    }
    case "no_answer":
      return "AI gave no usable answer. Nothing changed.";
    case "refused":
      return `AI suggested ${label(result.suggested_category)}, which this transaction cannot take: ${result.reason ?? "it was refused"}. Nothing changed.`;
    case "skipped":
      return `Not sent to the AI: ${result.reason ?? "it does not apply to this transaction"}.`;
    case "not_asked":
      return `Not asked: ${result.reason ?? "the provider failed"}.`;
  }
}

const OUTCOME_PHRASES = {
  changed: "changed",
  unchanged: "already right",
  below_confidence: "not sure enough",
  no_answer: "no usable answer",
  refused: "could not take the answer",
  skipped: "not sent",
  not_asked: "not asked",
} as const;

/** A whole call in a sentence: "Asked the AI about 3 transactions: 2
 * changed, 1 not sure enough." */
export function askSummaryText(out: AskOut): string {
  const parts = (Object.keys(OUTCOME_PHRASES) as (keyof typeof OUTCOME_PHRASES)[])
    .filter((key) => (out.counts[key] ?? 0) > 0)
    .map((key) => `${out.counts[key]} ${OUTCOME_PHRASES[key]}`);
  const asked = `Asked the AI about ${out.asked} ${out.asked === 1 ? "transaction" : "transactions"}`;
  const failed = out.provider_error ? ` The provider failed (${out.provider_error}).` : "";
  return `${asked}${parts.length ? `: ${parts.join(", ")}` : ""}.${failed}`;
}
