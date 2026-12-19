/* A transaction's history (#981): who made the row, how and when, and the
 * changes since, as GET /transactions/{transaction_id}/history answers.
 *
 * The words come only from the response's structure: the server decides what
 * the caller may see (a token's name only for whoever may manage it, the
 * Audit log link only for a caller who can open it), and the SPA keeps no
 * visibility rules of its own. */

import type { components } from "../api/schema";
import { api, errorDetail } from "./api";

export type TransactionHistory = components["schemas"]["TransactionHistory"];
export type HistoryActor = components["schemas"]["HistoryActor"];
export type HistoryChange = components["schemas"]["HistoryChange"];
export type HistoryCreated = components["schemas"]["HistoryCreated"];
export type HistoryChannel = NonNullable<HistoryChange["channel"]>;

/** One page of a row's history; `cursor` null for the newest page. */
export async function fetchHistoryPage(transactionId: string, cursor: string | null): Promise<TransactionHistory> {
  const { data, error } = await api.GET("/transactions/{transaction_id}/history", {
    params: { path: { transaction_id: transactionId }, query: cursor ? { cursor } : {} },
  });
  if (error || !data) throw new Error(errorDetail(error));
  return data;
}

/** Who an actor is, in words: "You", a person's name, a token's name (with
 * its owner when that is someone else: "my-agent (Alex's)"), or what the
 * caller may know of a token it may not see. */
export function actorName(actor: HistoryActor): string {
  if (actor.kind === "purser") return "Purser";
  if (actor.kind === "person") return actor.is_you ? "You" : (actor.user?.name ?? "Another person");
  if (actor.token) return actor.user && !actor.user.is_you ? `${actor.token.name} (${actor.user.name}'s)` : actor.token.name;
  return actor.user ? `An API token of ${actor.user.name}'s` : "Another person's API token";
}

const CHANNELS: Record<HistoryChannel, string> = {
  ui: "Purser UI",
  mcp: "via MCP",
  rest: "via the REST API",
};

/** How a request came in: "Purser UI", "via MCP", "via the REST API". */
export function channelWords(channel: HistoryChannel | null | undefined): string | null {
  return channel ? (CHANNELS[channel] ?? null) : null;
}

const PROVIDERS: Record<string, string> = { simplefin: "SimpleFIN", plaid: "Plaid" };
const FILE_FORMATS: Record<string, string> = {
  qif: "QIF",
  quicken: "Quicken",
  csv: "CSV",
  ofx: "OFX",
  qfx: "QFX",
};

export function providerName(provider: string): string {
  return PROVIDERS[provider] ?? provider;
}

export function fileFormatName(format: string): string {
  return FILE_FORMATS[format] ?? format.toUpperCase();
}

/** The line under a change: "You · Purser UI", "my-agent · API token · via
 * MCP", "Purser". */
export function changeBy(change: Pick<HistoryChange, "actor" | "channel">): { who: string; how: string | null } {
  const parts: string[] = [];
  if (change.actor.kind === "api_token" && change.actor.token) parts.push("API token");
  const channel = channelWords(change.channel);
  if (channel) parts.push(channel);
  return { who: actorName(change.actor), how: parts.length ? parts.join(" · ") : null };
}

export type CreatedWords = {
  icon: "person" | "token" | "bank" | "file" | "purser" | "unknown";
  who: string;
  how: string | null;
  /** The instant to show, null when it is not known; `whenPrefix` goes
   * before it ("Synced"). */
  at: string | null;
  whenPrefix: string | null;
};

/** The Created block in words. `day` formats the revocation instant as a
 * day in the household zone. `created` is null when the server could not
 * trace the row back to its first one (more corrections than one history
 * follows, #1003): the block says so rather than guess a maker. */
/** The row's text from where it came (decision 413): the register shows a
 * person's memo, so the bank's words (or a file's, or what was typed into an
 * older manual transaction) are read here. Null when there is none. */
export function createdText(created: HistoryCreated | null): { label: string; text: string } | null {
  const text = created?.bank_text?.trim();
  if (!created || !text) return null;
  switch (created.source) {
    case "bank_feed":
      return { label: "Bank text", text };
    case "file_import":
      return { label: "Imported text", text };
    case "person":
    case "api_token":
      return { label: "Text entered", text };
    default:
      return null;
  }
}

export function createdWords(created: HistoryCreated | null, day: (iso: string) => string): CreatedWords {
  if (!created) {
    return {
      icon: "unknown",
      who: "Not known",
      how: "Corrected more times than its history follows back",
      at: null,
      whenPrefix: null,
    };
  }
  const join = (parts: (string | null | undefined)[]) => {
    const kept = parts.filter((p): p is string => !!p);
    return kept.length ? kept.join(" · ") : null;
  };
  const base = { at: created.at, whenPrefix: null };
  switch (created.source) {
    case "person":
      return {
        ...base,
        icon: "person",
        who: created.actor ? actorName(created.actor) : "Another person",
        how: "Signed in to the Purser UI",
      };
    case "api_token": {
      const actor = created.actor;
      const token = actor?.kind === "api_token" ? actor.token : null;
      const kind = token ? (token.revoked_at ? `API token, revoked ${day(token.revoked_at)}` : "API token") : null;
      return {
        ...base,
        icon: "token",
        who: actor ? actorName(actor) : "Another person's API token",
        how: join([kind, channelWords(created.channel)]),
      };
    }
    case "bank_feed":
      return {
        icon: "bank",
        who: "From the bank feed",
        how: created.feed ? join([created.feed.connection, providerName(created.feed.provider)]) : null,
        at: created.feed?.synced_at ?? created.at,
        whenPrefix: "Synced",
      };
    case "file_import":
      return {
        ...base,
        icon: "file",
        who: "From a file import",
        how: join([
          created.file ? fileFormatName(created.file.format) : null,
          created.actor ? `imported by ${actorName(created.actor)}` : null,
        ]),
        at: created.file?.imported_at ?? created.at,
      };
    default:
      return {
        ...base,
        icon: "purser",
        who: "Purser",
        how: join([created.purser?.label, created.actor ? `started by ${actorName(created.actor)}` : null]),
      };
  }
}
