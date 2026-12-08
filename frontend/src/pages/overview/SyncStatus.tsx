import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { useFormatTimestamp } from "../../lib/clock";
import { Hint } from "../../components/Tooltip";
import { ErrorText } from "../../components/ui";
import { SyncNowButton, SyncResult, connectionsQuery, isLive, useSyncNow } from "../../components/SyncNow";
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
 * fetched, linking to Settings, Connections, and "Sync now" for every
 * connection in one request, offered to members as well as administrators
 * (#1203, decision 237). Nothing without a connection. */
export function SyncStatus() {
  const now = useNow();
  const formatTimestamp = useFormatTimestamp();
  const connections = useQuery(connectionsQuery);
  const sync = useSyncNow(null);

  const rows = connections.data ?? [];
  if (connections.error)
    return <ErrorText>{`Could not load bank connections: ${connections.error.message}`}</ErrorText>;
  if (rows.length === 0) return null;

  const latest = newest(rows.map((c) => c.last_fetch_at));
  const ago = latest ? relativeTime(latest, now) : null;
  const live = rows.filter(isLive);

  return (
    <>
      <Hint text={latest && formatTimestamp(latest)}>
        <Link to="/settings/connections" className="text-muted-foreground hover:text-foreground hover:underline">
          {ago ? `Bank feed synced ${ago}` : "Bank feed not synced yet"}
        </Link>
      </Hint>
      {live.length > 0 && <SyncNowButton sync={sync} connections={live} hint="Syncs every connected account" />}
      <SyncResult sync={sync} />
    </>
  );
}
