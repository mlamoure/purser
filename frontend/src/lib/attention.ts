/* Needs attention's counts (#750, decision 154): GET /attention/summary is the
 * one source of the types, their titles and help lines, their levels and
 * every number the web app shows for them (the main navigation's count, the
 * Dashboard preview's header, the page's chips). The server owns the table
 * (purser/attention.py); nothing here restates which type holds what, what a
 * level counts or how a title reads. */

import { useEffect } from "react";
import { keepPreviousData, queryOptions, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../api/schema";
import { api, errorDetail } from "./api";

export type AttentionSummary = components["schemas"]["AttentionSummaryOut"];
export type AttentionType = AttentionSummary["types"][number];
export type AttentionLevel = AttentionSummary["levels"][number];
export type LevelKey = AttentionLevel["key"];

/** The page every link into Needs attention opens. */
export const ATTENTION_PAGE = "/needs-attention";

/** Every summary query (one per account filter) starts with this key, so one
 * invalidation refreshes them all. */
export const ATTENTION_KEY = ["attention", "summary"] as const;

export const attentionSummaryQuery = (account = "") =>
  queryOptions({
    queryKey: [...ATTENTION_KEY, account],
    queryFn: async (): Promise<AttentionSummary> => {
      const { data, error } = await api.GET("/attention/summary", {
        params: { query: account ? { account } : {} },
      });
      if (error) throw new Error(errorDetail(error));
      return data!;
    },
    // The page keeps showing one account's counts while another's load.
    placeholderData: keepPreviousData,
    // Read by the navigation on every page: a page change reuses it, and a
    // decision refreshes it (useAttentionFollowsMutations).
    staleTime: 30_000,
  });

/** The summary for all accounts, or one account (`account`: its id). */
export function useAttentionSummary(account = "") {
  return useQuery(attentionSummaryQuery(account));
}

/** Any successful write can change what needs attention (a decision on a
 * card, a category set in a register, a rule, a setting), so each one
 * refreshes the summary once. Mounted once, by the app shell. */
export function useAttentionFollowsMutations() {
  const qc = useQueryClient();
  useEffect(
    () =>
      qc.getMutationCache().subscribe((event) => {
        if (event.type === "updated" && event.action.type === "success")
          void qc.invalidateQueries({ queryKey: ATTENTION_KEY });
      }),
    [qc],
  );
}

/** The type a `type` parameter names: its own key, or a key a link issued
 * before #750 carries (the server lists them per type in `legacy_keys`). */
export function resolveType(summary: AttentionSummary | undefined, key: string | null): AttentionType | undefined {
  if (!summary || !key) return undefined;
  return (
    summary.types.find((t) => t.key === key) ??
    summary.types.find((t) => t.legacy_keys.includes(key))
  );
}

export const levelOf = (summary: AttentionSummary, key: LevelKey) =>
  summary.levels.find((l) => l.key === key);

/** Problems and decisions show their items; recommendations and what was
 * done are quieter and come after them. */
export const isQuiet = (level: LevelKey) => level === "recommended" || level === "done";

/** The page, optionally filtered to one type and scrolled to one card. */
export function attentionPath(type?: string | null, card?: string | null): string {
  const query = new URLSearchParams();
  if (type) query.set("type", type);
  if (card) query.set("card", card);
  const search = query.toString();
  return search ? `${ATTENTION_PAGE}?${search}` : ATTENTION_PAGE;
}

/** The line above the types when nothing counts: "All clear." when no
 * problem or decision has anything; when only older uncategorized rows are
 * left (outside the window), "Nothing new needs a decision."; otherwise
 * nothing (the counts say it). */
export function clearLine(summary: AttentionSummary): string | null {
  if (summary.counted > 0) return null;
  const open = summary.types.some((t) => !isQuiet(t.level) && t.count > 0);
  return open ? "Nothing new needs a decision." : "All clear.";
}

/** "1 problem", "3 to decide": a level's counted number in words. */
export function levelCount(level: AttentionLevel): string {
  if (level.key === "problem") return `${level.counted} problem${level.counted === 1 ? "" : "s"}`;
  return `${level.counted} ${level.title.toLowerCase()}`;
}
