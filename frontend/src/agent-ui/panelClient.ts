import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { holdingPinKey } from "./holdingAnchors";

type Schemas = components["schemas"];
export type ThreadEntry = Schemas["Entry"];
export type Thread = Schemas["RequestOut"];
export type ThreadItem = Schemas["CompactItem"] | Schemas["PanelItem"];
export type ThreadChanges = Schemas["PanelChangesOut"];

export const threadListKey = ["agent-requests", "threads"] as const;
export const pinsKey = ["agent-requests", "pins"] as const;
export const threadKey = (id: string) => ["agent-requests", "thread", id] as const;
export const changesKey = (id: string) => ["agent-requests", "changes", id] as const;

export const THREAD_PAGE_SIZE = 30;

export async function getThreads(before: ThreadItem | null, signal?: AbortSignal) {
  const cursor = before ? {
    before: before.created_at,
    before_id: before.id,
    before_open: before.status === "queued" || before.status === "claimed",
  } : {};
  const { data, error } = await api.GET("/agent-requests", {
    params: { query: { limit: THREAD_PAGE_SIZE, ...cursor } },
    signal,
  });
  if (!data) throw new Error(errorDetail(error));
  return data;
}

export type Pin = { id: string; expiresAt: number | null };
export type Pins = { transactions: Map<string, Pin>; holdings: Map<string, Pin> };

/** The newest eligible thread per transaction and per holding (keyed by
 * `holdingPinKey`), each with when its pin lapses. */
export async function getPins(signal?: AbortSignal): Promise<Pins> {
  const limit = 100;
  const pins: Pins = { transactions: new Map(), holdings: new Map() };
  let before: string | undefined;
  let beforeId: string | undefined;
  while (!signal?.aborted) {
    const { data, error } = await api.GET("/agent-requests", {
      params: { query: { for_pins: true, limit, before, before_id: beforeId } }, signal,
    });
    if (!data) throw new Error(errorDetail(error));
    for (const item of data) {
      if (!("transaction_ids" in item)) continue;
      const expiresAt = item.status === "answered" && item.answered_at
        ? Date.parse(item.answered_at) + 7 * 24 * 60 * 60 * 1_000
        : null;
      const pin = { id: item.id, expiresAt };
      for (const id of item.transaction_ids) {
        if (!pins.transactions.has(id)) pins.transactions.set(id, pin);
      }
      for (const holding of item.holdings ?? []) {
        const key = holdingPinKey(holding.symbol, holding.account_id);
        if (!pins.holdings.has(key)) pins.holdings.set(key, pin);
      }
    }
    const last = data.at(-1);
    if (data.length < limit || !last) return pins;
    before = last.created_at;
    beforeId = last.id;
  }
  return pins;
}

export async function getThread(id: string, signal?: AbortSignal): Promise<Thread> {
  const { data, error } = await api.GET("/agent-requests/{id}", { params: { path: { id } }, signal });
  if (!data) throw new Error(errorDetail(error));
  return data;
}

export async function getChanges(id: string, signal?: AbortSignal) {
  const { data, error } = await api.GET("/agent-requests/{id}/changes", { params: { path: { id } }, signal });
  if (!data) throw new Error(errorDetail(error));
  return data;
}

export async function markSeen(id: string, answerId: string) {
  const { data, error } = await api.POST("/agent-requests/{id}/seen", {
    params: { path: { id } },
    body: { answer_id: answerId },
  });
  if (!data) throw new Error(errorDetail(error));
  return data;
}

export async function reply(id: string, body: Schemas["ReplyIn"]) {
  const { data, error } = await api.POST("/agent-requests/{id}/reply", {
    params: { path: { id } }, body,
  });
  if (!data) throw new Error(errorDetail(error));
  return data;
}

export async function resend(id: string) {
  const { data, error } = await api.POST("/agent-requests/{id}/resend", { params: { path: { id } } });
  if (!data) throw new Error(errorDetail(error));
  return data;
}

export const threadQuery = (id: string, enabled = true) => ({
  queryKey: threadKey(id),
  queryFn: ({ signal }: { signal: AbortSignal }) => getThread(id, signal),
  enabled,
});

export const changesQuery = (id: string, enabled: boolean) => ({
  queryKey: changesKey(id),
  queryFn: async ({ signal }: { signal: AbortSignal }): Promise<ThreadChanges> => {
    const changes = await getChanges(id, signal);
    if (!("answer_changed" in changes)) throw new Error("Could not load the conversation’s changes.");
    return changes;
  },
  enabled,
});

export function latestEntry(thread: Thread | undefined, matches: (entry: ThreadEntry) => boolean) {
  if (!thread) return;
  for (let index = thread.entries.length - 1; index >= 0; index -= 1) {
    const entry = thread.entries[index];
    if (matches(entry)) return entry;
  }
}

export const latestAnswer = (thread: Thread | undefined) => latestEntry(thread, (entry) => entry.kind === "answer");

export const hasNewAnswer = (thread: Pick<Thread, "status" | "seen_at">) =>
  thread.status === "answered" && thread.seen_at === null;
