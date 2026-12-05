import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import { useFormatTimestamp } from "../../lib/clock";
import { useIsAdmin } from "../../lib/useIsAdmin";
import { Hint } from "../../components/Tooltip";
import { Button, ErrorText } from "../../components/ui";
import { latest as newest, relativeTime } from "../../lib/relativeTime";

/** The current time, refreshed each minute so "synced 2 minutes ago" moves. */
function useNow(): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(id);
  }, []);
  return now;
}

/** The Overview header's bank feed line (#826): when any connection last
 * fetched, linking to Settings, Connections, and for an admin "Sync now",
 * which runs the existing sync for each connection. Nothing without a
 * connection. */
export function SyncStatus() {
  const isAdmin = useIsAdmin();
  const qc = useQueryClient();
  const now = useNow();
  const formatTimestamp = useFormatTimestamp();
  const [error, setError] = useState<string | null>(null);

  const connections = useQuery({
    queryKey: ["connections", "overview"],
    queryFn: async () => {
      const { data, error: err } = await api.GET("/connections");
      if (err) throw new Error(errorDetail(err));
      return data ?? [];
    },
  });

  const sync = useMutation({
    mutationFn: async (ids: string[]) => {
      const failures: string[] = [];
      for (const id of ids) {
        const { error: err } = await api.POST("/connections/{connection_id}/sync", {
          params: { path: { connection_id: id } },
        });
        if (err) failures.push(errorDetail(err));
      }
      if (failures.length) throw new Error(failures.join("; "));
    },
    onMutate: () => setError(null),
    onError: (e) => setError(`Sync failed: ${e.message}`),
    onSettled: () => {
      // A sync can change every figure on the page.
      for (const key of ["connections", "accounts", "networth", "transactions", "spending", "forecast", "attention", "budget-status"])
        qc.invalidateQueries({ queryKey: [key] });
    },
  });

  const rows = connections.data ?? [];
  if (connections.error)
    return <ErrorText>{`Could not load bank connections: ${connections.error.message}`}</ErrorText>;
  if (rows.length === 0) return null;

  const latest = newest(rows.map((c) => c.last_fetch_at));
  const ago = latest ? relativeTime(latest, now) : null;

  return (
    <>
      <Hint text={latest && formatTimestamp(latest)}>
        <Link to="/settings/connections" className="text-muted-foreground hover:text-foreground hover:underline">
          {ago ? `Bank feed synced ${ago}` : "Bank feed not synced yet"}
        </Link>
      </Hint>
      {isAdmin && (
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={sync.isPending}
          onClick={() => sync.mutate(rows.map((c) => c.id))}
        >
          {sync.isPending ? "Syncing…" : "Sync now"}
        </Button>
      )}
      {error && <ErrorText>{error}</ErrorText>}
    </>
  );
}
