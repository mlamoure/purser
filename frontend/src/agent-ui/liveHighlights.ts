import { notifyManager, QueryClient, replaceEqualDeep, type QueryFilters } from "@tanstack/react-query";
import type { Changed } from "../lib/live";

export type HighlightRow = {
  type: string;
  id: string;
  element: () => HTMLElement | null;
  valueKey: () => string;
  capture: () => (named: boolean, agent: boolean, compare: boolean) => void;
  clear: () => void;
};

function onScreen(node: HTMLElement | null) {
  if (!node?.isConnected) return false;
  const rect = node.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.right > 0 &&
    rect.top < window.innerHeight && rect.left < window.innerWidth;
}

export function captureChangedRows(rows: Set<HighlightRow>, message: Changed) {
  const displayed = new Map<HighlightRow, { node: HTMLElement; show: ReturnType<HighlightRow["capture"]> }>();
  for (const row of rows) {
    const node = row.element();
    if (node && onScreen(node)) displayed.set(row, { node, show: row.capture() });
  }

  return () => {
    const beforePublishing = new Map([...displayed.keys()].map((row) => [row, row.valueKey()]));
    return (allCurrent: boolean, published: boolean) => {
      for (const row of rows) {
        const node = row.element();
        if (!onScreen(node)) continue;
        const named = message.entities.some((entity) => entity.type === row.type && entity.id === row.id);
        const before = displayed.get(row);
        const show = before && before.node === node ? before.show : named ? row.capture() : undefined;
        // Members can receive claim IDs without receiving the writer's token ID.
        const compare = allCurrent || (published && beforePublishing.get(row) !== row.valueKey());
        show?.(named, named && !!message.request_ids?.length, compare);
      }
    };
  };
}

type PrepareHighlights = ReturnType<typeof captureChangedRows>;

/** Read in a separate cache so an ordinary invalidation and a notice can both
 * finish. Reuse the query options and state, including loaded infinite pages.
 * Publish a result only if the displayed query has no newer result. */
export async function refreshLedgerNotice(
  client: QueryClient, filters: QueryFilters, signal: AbortSignal, prepare: PrepareHighlights,
) {
  const cache = client.getQueryCache();
  await client.invalidateQueries({ ...filters, refetchType: "none" });
  if (signal.aborted) return;
  const queries = cache.findAll({ ...filters, type: "active" })
    .filter((query) => !query.isDisabled() && !query.isStatic());
  const reads = new QueryClient();
  const cancel = () => reads.clear();
  signal.addEventListener("abort", cancel, { once: true });
  try {
    const results = await Promise.all(queries.map(async (query) => {
      const version = query.state.dataUpdateCount;
      const priorFetch = query.promise;
      const read = reads.getQueryCache().build(reads, {
        ...query.options, queryKey: query.queryKey, queryHash: query.queryHash, retry: false,
      }, { ...query.state, fetchStatus: "idle" });
      const fetch = read.fetch().catch(() => undefined);
      if (read.state.fetchStatus === "paused") {
        void read.cancel();
        return null;
      }
      const data = await fetch;
      return data === undefined ? null : { query, version, priorFetch, data };
    }));
    const completed = results.filter((result) => result !== null);
    if (signal.aborted || !completed.length) return;
    const show = prepare();
    const published = notifyManager.batch(() => completed.flatMap(({ query, version, priorFetch, data }) => {
      if (!query.isActive() || cache.get(query.queryHash) !== query) return [];
      if (query.state.dataUpdateCount === version) {
        // Let reads started after the notice finish. An older fetch still in
        // flight could otherwise put pre-notice data back into the cache.
        if (query.state.fetchStatus !== "idle" && query.promise === priorFetch) {
          void query.cancel({ revert: true });
        }
        return [{ query, data: query.setData(data, { manual: true }) }];
      }
      // A normal refresh can already have delivered the same value.
      return [{ query, data: replaceEqualDeep(query.state.data, data) }];
    }));
    await new Promise<void>((resolve) => {
      // The displayed rows receive the published data before the comparison.
      notifyManager.schedule(() => {
        if (!signal.aborted && published.length) {
          const allCurrent = published.length === queries.length &&
            published.every(({ query, data }) => Object.is(query.state.data, data));
          const displayedResult = published.some(({ query, data }) => Object.is(query.state.data, data));
          show(allCurrent, displayedResult);
        }
        resolve();
      });
    });
  } finally {
    signal.removeEventListener("abort", cancel);
    reads.clear();
  }
}
