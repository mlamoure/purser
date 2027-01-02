/* The register's views (#1186, decision 229), shared by the account register
 * (three tabs and a secondary filter) and the Transactions page (one select).
 *
 * - All activity: pending and posted rows with the actual entries still
 *   waiting for their bank row; narrowed to pending or posted alone.
 * - Unmatched: actual entries still waiting for the bank's row (a hand
 *   entry dated today or earlier, a pending hand-made transfer whose side on
 *   a fed account no bank row backs, a waiting split entry).
 * - Upcoming: plans (schedule occurrences, other expected rows, hand entries
 *   dated ahead).
 *
 * The address carries the API's own `status` value for the view, so a link
 * reads the same on both pages; no `status` is All activity. */

import type { components } from "../api/schema";

type TransactionOut = components["schemas"]["TransactionOut"];

/** Row status comes from the server. The words and shade are shared by the lists. */
export function registerRowTiming(state: TransactionOut["register_state"]) {
  if (state === "planned" || state === "late") {
    return { message: "Planned. Not in the balance yet.", shaded: true };
  }
  if (state === "waiting") {
    return { message: "Waiting to clear. Not in the balance yet.", shaded: true };
  }
  if (state === "future_recorded") {
    return { message: "Recorded. Already in the balance.", shaded: false };
  }
  return null;
}

export type RegisterStatus = "all" | "pending" | "posted" | "unmatched" | "upcoming";

/** What each choice sends as `GET /transactions`'s `status`. */
export const STATUS_QUERY: Record<RegisterStatus, string[]> = {
  all: ["pending", "posted", "unmatched"],
  pending: ["pending"],
  posted: ["posted"],
  unmatched: ["unmatched"],
  upcoming: ["upcoming"],
};

/** `?status=` as a page receives it. Links made before the views carry the
 * values of the status filter they replaced: `expected` opens Upcoming and
 * `hand_entered` Unmatched. */
export function statusFromParam(value: string | null): RegisterStatus {
  if (value === "pending" || value === "posted" || value === "unmatched" || value === "upcoming") return value;
  if (value === "expected") return "upcoming";
  if (value === "hand_entered") return "unmatched";
  return "all";
}

/** The `status` a choice writes to the address: none for All activity. */
export function statusToParam(value: RegisterStatus): string {
  return value === "all" ? "" : value;
}

/** An entry made ahead of the bank (#824): an expected or pending row no schedule made
 * that a person or an agent entered, waiting for the bank's row to match it
 * (the server's `status=hand_entered`). The copy an undone match leaves of
 * one keeps its origin, so it is one too; a manual import's uncleared rows
 * are plain expected rows. */
export function isHandEntry(t: Pick<TransactionOut, "status" | "schedule_id" | "origin"> & Partial<Pick<TransactionOut, "is_transfer">>): boolean {
  return (t.status === "expected" || (t.status === "pending" && !t.is_transfer)) &&
    !t.schedule_id && (t.origin === "human" || t.origin === "agent");
}

/** The view an expected row is listed in, for a link to it: a hand entry
 * dated on or before `today` is an actual entry waiting for the bank
 * (Unmatched), every other expected row a plan (Upcoming). */
export function expectedRowView(
  t: Pick<TransactionOut, "status" | "schedule_id" | "origin" | "date">,
  today: string,
): "pending" | "unmatched" | "upcoming" {
  if (t.status === "pending") return "pending";
  return isHandEntry(t) && t.date <= today ? "unmatched" : "upcoming";
}
