/* Sync now (#1203, decision 237): the one way a page starts a sync. The
 * account page syncs the account's connection, the Accounts page and the
 * Overview sync every connection with one request, and each connection card
 * under Settings, Connections syncs its own. Every place uses `useSyncNow`
 * (the request, its pending state and its outcome, and the one list of
 * reads a sync can change), `SyncNowButton` ("Sync now" / "Syncing…", and
 * the request limit) and, for the line after it, `SyncResult`. Administrators
 * and members alike may sync. */

import { useMutation, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { useFormatTimestamp } from "../lib/clock";
import { formatDate } from "../lib/dates";
import { providerName } from "../lib/feedProviders";
import { cn } from "../lib/utils";
import { Hint } from "./Tooltip";
import { Button } from "./ui";

type HealthOut = components["schemas"]["HealthOut"];
/** One connection's sync: a single sync's answer is made into one of these. */
export type SyncEntry = components["schemas"]["ConnectionSyncOut"];

/** GET /connections, for a page that offers Sync now or says when a
 * connection last synced. */
export const connectionsQuery = {
  queryKey: ["connections", "list"],
  queryFn: async (): Promise<HealthOut[]> => {
    const { data, error } = await api.GET("/connections");
    if (error) throw new Error(errorDetail(error));
    return data ?? [];
  },
};

/** A connection a sync can reach: every one that is not removed (decision 207). */
export const isLive = (c: HealthOut): boolean => c.status !== "disabled";

/** Every read a sync can change: the connections themselves, the rows it
 * imports, and what the matching pass settles against them (bills,
 * paychecks, transfers). The categorization pass runs after the answer, so
 * its categories show at the next read. */
const SYNC_CHANGES = [
  "connections",
  "bank-feed",
  "discovered",
  "inventory",
  "accounts",
  "account",
  "balance-chart",
  "networth",
  "transactions",
  "transaction",
  "register",
  "needs-review",
  "spending",
  "spending-summary",
  "budget-status",
  "forecast",
  "expected",
  "late-bills",
  "schedules",
  "proposed-matches",
  "transfer-candidates",
  "suggestions",
  "attention",
  "positions",
  "holdings-summary",
  "holdings-portfolio",
];

function refreshAfterSync(qc: QueryClient) {
  for (const key of SYNC_CHANGES) void qc.invalidateQueries({ queryKey: [key] });
}

/** When the pages read again after a sync that brought something: the
 * answer comes once the import is done, and the matching and categorization
 * passes run after it, so what they settle (a bill beside its payment, a
 * new row's category) shows without the person leaving the page. The app
 * does not refetch on window focus. */
const LATER_MS = [30_000, 120_000, 300_000];

// Module-level, not a component's: the timers outlive the page that pressed
// the button (the query client does too). A later sync that brought
// something replaces them.
let later: ReturnType<typeof setTimeout>[] = [];

/** Whether a sync's answer brought anything: new rows, or pending rows the
 * bank replaced. */
function arrived(entries: SyncEntry[]): boolean {
  return entries.some(
    (e) =>
      e.ok &&
      ((e.imported ?? 0) > 0 || (e.voided_pendings ?? 0) > 0 || (e.accounts ?? []).some((a) => a.imported > 0)),
  );
}

function refreshLater(qc: QueryClient, entries: SyncEntry[]) {
  // A sync with nothing new leaves an earlier sync's timers running: its
  // passes may still be settling that sync's rows.
  if (!arrived(entries)) return;
  for (const timer of later) clearTimeout(timer);
  later = LATER_MS.map((ms) => setTimeout(() => refreshAfterSync(qc), ms));
}

/** Sync `connection`, or every connection with one request when it is null
 * (`POST /connections/sync`). The outcome is a list of entries either way;
 * a single connection's refusal is the mutation's error (the server's own
 * words), while one connection's failure in a sync of all of them is an
 * entry with `ok: false` and the rest still count. The reads a sync can
 * change refresh at the answer and, after a sync that brought something,
 * again 30 seconds, 2 minutes and 5 minutes later (`refreshLater`). */
export function useSyncNow(connection: HealthOut | null) {
  const qc = useQueryClient();
  const mutation = useMutation({
    mutationFn: async (): Promise<SyncEntry[]> => {
      if (connection) {
        const { data, error } = await api.POST("/connections/{connection_id}/sync", {
          params: { path: { connection_id: connection.id } },
        });
        if (error) throw new Error(errorDetail(error));
        return [{ ...data!, connection_id: connection.id, provider: connection.provider, ok: true, error: null }];
      }
      const { data, error } = await api.POST("/connections/sync");
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
    onSuccess: (entries) => refreshLater(qc, entries),
    onSettled: () => refreshAfterSync(qc),
  });
  return { ...mutation, every: connection === null };
}

export type SyncNow = ReturnType<typeof useSyncNow>;

/** What a sync of one connection covers, from the provider's trait: a Plaid
 * link is one bank login; a SimpleFIN connection may hold several banks. */
export function connectionScope(
  connection: HealthOut,
  { includeProvider = true }: { includeProvider?: boolean } = {},
): string {
  if (connection.one_login) return "Syncs every account at this bank login";
  const provider = includeProvider ? `${providerName(connection.provider)} ` : "";
  return `Syncs every account on this ${provider}connection`;
}

/** When the day's requests are used on every connection a sync would reach,
 * the earliest moment one is available again; null while any has requests
 * left. */
function nextRequest(connections: HealthOut[], now: number): string | null {
  let earliest: string | null = null;
  for (const c of connections) {
    const at = c.next_fetch_at ? Date.parse(c.next_fetch_at) : NaN;
    if (Number.isNaN(at) || at <= now) return null;
    if (earliest === null || at < Date.parse(earliest)) earliest = c.next_fetch_at!;
  }
  return earliest;
}

/** "Sync now", and "Syncing…" while it runs. Its hint says what it covers;
 * once the day's requests are used it is switched off and its hint says when
 * the next is available. `connections` are the ones the sync reaches. */
export function SyncNowButton({
  sync,
  connections,
  hint,
}: {
  sync: SyncNow;
  connections: HealthOut[];
  hint: string;
}) {
  const formatTimestamp = useFormatTimestamp();
  const next = nextRequest(connections, Date.now());
  const limit = next ? `Today's requests are used. Next request available ${formatTimestamp(next)}.` : null;
  const button = (
    <Button
      type="button"
      variant="outline"
      size="sm"
      disabled={sync.isPending || !!limit}
      disabledReason={sync.isPending ? null : limit}
      onClick={() => sync.mutate()}
    >
      {sync.isPending ? "Syncing…" : "Sync now"}
    </Button>
  );
  // The limit's hint is the button's own (a switched-off button's reason).
  return limit ? button : <Hint text={hint}>{button}</Hint>;
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

function newRows(n: number): string {
  return n > 0 ? plural(n, "new transaction", "new transactions") : "No new transactions";
}

/** The Accounts summary identifies the connection providers. The account
 * page already shows its provider in the header. */
function Reported({ providers }: { providers?: string[] }) {
  const message = providers
    ? `${providers.map(providerName).join(" and ")} reported with the latest sync:`
    : "To review sync issues,";
  return (
    <>
      {" · "}{message}{" "}
      <Link to="/settings/connections" className="text-primary underline">
        see Connections
      </Link>
    </>
  );
}

const reported = (e: SyncEntry) => e.ok && ((e.issues?.length ?? 0) > 0 || (e.errors?.length ?? 0) > 0);

/** The line a finished sync leaves, announced politely; a failed request is
 * an alert with the server's own words. With `accountId` it speaks of that
 * account (its new rows, or that nothing is new and when its bank last
 * reported); otherwise of every connection the sync reached. */
export function SyncResult({
  sync,
  accountId,
  className,
}: {
  sync: SyncNow;
  accountId?: string;
  className?: string;
}) {
  if (sync.error)
    return (
      <p role="alert" className={cn("text-[13px] text-destructive", className)}>
        {`Sync failed: ${sync.error.message}`}
      </p>
    );
  const entries = sync.data;
  if (!entries || sync.isPending) return null;
  const issues = [...new Set(entries.filter(reported).map((e) => e.provider))];

  if (accountId) {
    const account = entries.flatMap((e) => e.accounts ?? []).find((a) => a.account_id === accountId);
    const imported = account?.imported ?? 0;
    return (
      <p role="status" className={cn("text-[13px] text-muted-foreground", className)}>
        {newRows(imported)}
        {imported === 0 && account?.balance_date && ` · Bank last reported ${formatDate(account.balance_date)}`}
        {issues.length > 0 && <Reported />}
      </p>
    );
  }

  const synced = entries.filter((e) => e.ok);
  const failed = entries.filter((e) => !e.ok);
  const imported = synced.reduce((n, e) => n + (e.accounts ?? []).reduce((m, a) => m + a.imported, 0), 0);
  const connections = failed.length
    ? `${synced.length} of ${entries.length} connections synced`
    : `${plural(synced.length, "connection", "connections")} synced`;
  return (
    <p role="status" className={cn("text-[13px] text-muted-foreground", className)}>
      {newRows(imported)}
      {sync.every && ` · ${connections}`}
      {failed.map((e) => (
        <span key={e.connection_id} className="text-destructive">
          {` · ${providerName(e.provider)} did not sync: ${e.error ?? "the sync failed"}`}
        </span>
      ))}
      {issues.length > 0 && <Reported providers={issues} />}
    </p>
  );
}
