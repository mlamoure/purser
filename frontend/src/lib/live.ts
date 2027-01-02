/* `/live`: TanStack queries read through subscriptions (#1331, decision 317).
 *
 * A subscription is exactly a REST GET. While the socket is open, every GET a
 * query makes through `api` becomes a subscription: its first answer is the
 * snapshot, and the server pushes an `update` whenever the answer changes.
 * An update re-runs the queries that read that GET, and their reads are
 * served from the pushed body, so nothing polls and nothing is fetched twice.
 *
 * How a read finds its query: every query runs through `livePersister` (the
 * QueryClient's default `persister`), which names the query while its
 * function starts; a GET made after an `await` inside the function belongs to
 * the queries still fetching. A GET made outside any query (a mutation, an
 * event handler) goes over HTTP as before, and so does every GET while the
 * socket is closed: then the 30-second polling fallback applies. */

import { useSyncExternalStore } from "react";
import type { Query, QueryClient, QueryFunction, QueryFunctionContext, QueryKey } from "@tanstack/react-query";

type Entity = { type: string; id: string };
/** An ID-only row notice: which rows a write changed, for the glow (decision 285). */
export type Changed = { type: "changed"; entities: Entity[]; token_id?: string; request_ids?: string[]; bulk?: true };

export type LiveHandlers = {
  /** Row notices, as they arrive (before that write's updates). */
  onChanged?: (message: Changed) => void;
  /** Bodies changed for these queries (by hash). The pushed bodies are ready
   * to be read; the handler refreshes the queries (the glow wraps this). */
  onUpdates?: (queryHashes: Set<string>) => void;
  onOpen?: () => void;
};

type QueryValue = string | string[];
type Waiter = (answered: boolean) => void;
type Entry = {
  id: string;
  path: string;
  query: Record<string, QueryValue>;
  etag?: string;
  status?: number;
  body?: unknown;
  version: number;
  owners: Set<string>;
  waiters: Waiter[];
  asking: boolean;
  idleSince?: number;
};

const ASK_TIMEOUT_MS = 15_000;
const QUIET_MS = 30_000;
const REPLY_TIMEOUT_MS = 10_000;
const BATCH_QUIET_MS = 40;
const BATCH_MAX_MS = 250;
const SWEEP_MS = 5_000;
const IDLE_GRACE_MS = 10_000;
// Closed for a newer socket of the same session (4429: too many tabs): wait
// until this tab is looked at again, then this long, doubling to the cap.
const EVICTED_RETRY_MS = 30_000;
const EVICTED_RETRY_MAX_MS = 5 * 60_000;
// Answers read over HTTP from then on: not subscribable, or too large for the socket.
const NOT_LIVE_CODES = new Set(["not_live", "not_found", "bad_request", "too_large"]);

function object(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function queryOf(params: URLSearchParams): Record<string, QueryValue> {
  const query: Record<string, QueryValue> = {};
  for (const name of new Set(params.keys())) {
    const values = params.getAll(name);
    query[name] = values.length === 1 ? values[0] : values;
  }
  return query;
}

function keyOf(path: string, query: Record<string, QueryValue>) {
  return `${path}?${JSON.stringify(Object.keys(query).sort().map((name) => [name, query[name]]))}`;
}

function decodeChanged(message: Record<string, unknown>): Changed | null {
  if (message.bulk === true) return { type: "changed", bulk: true, entities: [] };
  const entities = message.entities;
  if (!Array.isArray(entities) || !entities.every((e) => object(e) && typeof e.type === "string" && typeof e.id === "string")) {
    return null;
  }
  const ids = message.request_ids;
  return {
    type: "changed",
    entities: entities as Entity[],
    token_id: typeof message.token_id === "string" ? message.token_id : undefined,
    request_ids: Array.isArray(ids) && ids.every((id) => typeof id === "string") ? ids as string[] : undefined,
  };
}

export class LiveBridge {
  connected = false;
  private socket: WebSocket | undefined;
  private client: QueryClient | undefined;
  private handlers: LiveHandlers = {};
  private entries = new Map<string, Entry>();
  private byId = new Map<string, Entry>();
  private nextId = 1;
  /** GET keys (path and query) read over HTTP: refused or too large. */
  private notLive = new Set<string>();
  /** Queries that read over HTTP while connected: refreshed on each row notice. */
  private httpReaders = new Set<string>();
  /** query hash -> the GET keys its last completed run read */
  private reads = new Map<string, Set<string>>();
  /** query hash + key -> the entry version that query last read */
  private consumed = new Map<string, number>();
  /** runs in progress: query hash -> the keys read so far */
  private collecting = new Map<string, Set<string>>();
  private current: string | null = null;
  private listeners = new Set<() => void>();
  private pending = new Set<string>();
  private batchTimer: ReturnType<typeof setTimeout> | undefined;
  private batchStarted = 0;
  private sweepTimer: ReturnType<typeof setInterval> | undefined;
  private retryTimer: ReturnType<typeof setTimeout> | undefined;
  private watchdog: ReturnType<typeof setTimeout> | undefined;
  private retryMs = 1_000;
  private stopped = true;
  private evicted = false;
  private evictedRetryMs = EVICTED_RETRY_MS;
  /** Queries read over HTTP, waiting for the batch to refresh them. */
  private httpPending = new Set<string>();
  /** Queries whose run in progress read something over HTTP. */
  private httpThisRun = new Set<string>();
  private onUnauthorized: (() => void) | null = null;

  // --- connection ------------------------------------------------------

  start(client: QueryClient, handlers: LiveHandlers, onUnauthorized?: () => void) {
    this.client = client;
    this.handlers = handlers;
    this.onUnauthorized = onUnauthorized ?? null;
    if (!this.stopped) return;
    this.stopped = false;
    this.evicted = false;
    this.evictedRetryMs = EVICTED_RETRY_MS;
    document.addEventListener("visibilitychange", this.seen);
    window.addEventListener("focus", this.seen);
    this.connect();
  }

  stop() {
    this.stopped = true;
    document.removeEventListener("visibilitychange", this.seen);
    window.removeEventListener("focus", this.seen);
    clearTimeout(this.watchdog);
    clearTimeout(this.retryTimer);
    clearTimeout(this.batchTimer);
    clearInterval(this.sweepTimer);
    this.sweepTimer = undefined;
    const socket = this.socket;
    this.socket = undefined;
    if (socket) {
      socket.onopen = socket.onclose = socket.onmessage = null;
      socket.close();
    }
    this.setConnected(false);
    this.reset();
  }

  /** Forget every subscription and read (tests; a closed provider). */
  reset() {
    for (const entry of this.entries.values()) this.release(entry);
    this.entries.clear();
    this.byId.clear();
    this.reads.clear();
    this.consumed.clear();
    this.pending.clear();
    this.httpPending.clear();
    this.notLive.clear();
    this.httpReaders.clear();
    this.nextId = 1;
  }

  subscribeState = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  private setConnected(connected: boolean) {
    if (this.connected === connected) return;
    this.connected = connected;
    this.listeners.forEach((listener) => listener());
  }

  private connect() {
    if (this.stopped || typeof WebSocket === "undefined") return;
    const url = new URL("/live", window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    let socket: WebSocket;
    try {
      socket = new WebSocket(url);
    } catch {
      this.retry();
      return;
    }
    this.socket = socket;
    const disconnected = (event?: { code?: number }) => {
      if (this.socket !== socket) return;
      clearTimeout(this.watchdog);
      this.socket = undefined;
      this.setConnected(false);
      clearInterval(this.sweepTimer);
      this.sweepTimer = undefined;
      for (const entry of this.entries.values()) {
        entry.asking = false;
        this.release(entry);
      }
      if (event?.code === 4401) this.onUnauthorized?.();
      if (event?.code === 4429) {
        // Another tab of this session took the socket. Reconnecting now would
        // close the next tab's, and so on: wait until this tab is looked at.
        this.evicted = true;
        return;
      }
      this.retry();
    };
    socket.onclose = disconnected;
    // A broken path can swallow the close handshake too. Start retrying
    // immediately and ignore any late events from the old socket.
    const expire = () => {
      disconnected();
      socket.close();
    };
    this.watchdog = setTimeout(expire, REPLY_TIMEOUT_MS);
    socket.onmessage = ({ data }) => {
      if (this.socket !== socket) return;
      this.receive(data);
      if (!this.connected || this.socket !== socket) return;
      clearTimeout(this.watchdog);
      this.watchdog = setTimeout(() => {
        // Browsers hide protocol pings. An unknown path gets a not_found
        // reply without running a read or holding a subscription.
        this.send({ type: "subscribe", id: "probe", path: "/_live_probe", query: {} });
        this.watchdog = setTimeout(expire, REPLY_TIMEOUT_MS);
      }, QUIET_MS);
    };
  }

  /** A tab that lost its socket to a newer one comes back when it is seen. */
  private seen = () => {
    if (!this.evicted || this.stopped || this.socket || document.visibilityState === "hidden") return;
    this.evicted = false;
    clearTimeout(this.retryTimer);
    this.retryTimer = setTimeout(() => this.connect(), this.evictedRetryMs);
    this.evictedRetryMs = Math.min(this.evictedRetryMs * 2, EVICTED_RETRY_MAX_MS);
  };

  private retry() {
    if (this.stopped) return;
    this.retryTimer = setTimeout(() => this.connect(), this.retryMs);
    this.retryMs = Math.min(this.retryMs * 2, 30_000);
  }

  private send(message: object) {
    if (this.socket && this.connected) this.socket.send(JSON.stringify(message));
  }

  private opened() {
    this.retryMs = 1_000;
    this.setConnected(true);
    // Reconnect: re-subscribe what is still read, with the last ETag; the
    // server answers `unchanged` or a fresh snapshot.
    for (const entry of this.entries.values()) this.ask(entry);
    this.sweepTimer ??= setInterval(() => this.sweep(), SWEEP_MS);
    this.handlers.onOpen?.();
  }

  // --- frames -----------------------------------------------------------

  private receive(data: unknown) {
    if (typeof data !== "string") return;
    let message: unknown;
    try {
      message = JSON.parse(data);
    } catch {
      return;
    }
    if (!object(message)) return;
    if (message.type === "ready") {
      if (!this.connected) this.opened();
      return;
    }
    if (message.type === "changed") {
      const changed = decodeChanged(message);
      if (changed) this.handlers.onChanged?.(changed);
      // Reads the socket cannot carry get no updates: a write refreshes them,
      // in the same batch as the updates.
      if (this.httpReaders.size) {
        this.httpReaders.forEach((hash) => this.httpPending.add(hash));
        this.schedule();
      }
      return;
    }
    if (message.type === "refetch" && Array.isArray(message.ids)) {
      for (const id of message.ids) {
        const entry = typeof id === "string" ? this.byId.get(id) : undefined;
        if (entry) this.ask(entry);
      }
      return;
    }
    const entry = typeof message.id === "string" ? this.byId.get(message.id) : undefined;
    if (!entry) return;
    if (message.type === "error") {
      if (typeof message.code === "string" && NOT_LIVE_CODES.has(message.code)) {
        this.notLive.add(keyOf(entry.path, entry.query));
      }
      this.drop(entry);
      return;
    }
    if (message.status === 401) {
      // The session this socket opened with ended. The browser may hold a
      // newer one already (a password change replaces its cookie), so the
      // answer that counts is the one over HTTP (#1556).
      this.drop(entry);
      return;
    }
    if (typeof message.etag !== "string") return;
    if (message.type === "unchanged") {
      entry.etag = message.etag;
      entry.asking = false;
      this.release(entry, entry.body !== undefined);
      return;
    }
    if ((message.type === "snapshot" || message.type === "update") && typeof message.status === "number") {
      const changed = entry.body !== undefined && entry.etag !== message.etag;
      entry.etag = message.etag;
      entry.status = message.status;
      entry.body = message.body;
      entry.asking = false;
      if (changed || entry.version === 0) entry.version += 1;
      this.release(entry, true);
      if (changed) this.queue(entry);
    }
  }

  private release(entry: Entry, answered = false) {
    const waiters = entry.waiters;
    entry.waiters = [];
    waiters.forEach((resolve) => resolve(answered));
  }

  private drop(entry: Entry) {
    this.entries.delete(keyOf(entry.path, entry.query));
    this.byId.delete(entry.id);
    entry.asking = false;
    this.release(entry);
  }

  private queue(entry: Entry) {
    entry.owners.forEach((hash) => this.pending.add(hash));
    this.schedule();
  }

  private schedule() {
    const now = Date.now();
    if (this.batchTimer === undefined) this.batchStarted = now;
    clearTimeout(this.batchTimer);
    // Apply a burst of updates together: one glow, one refresh per query.
    const wait = Math.max(0, Math.min(BATCH_QUIET_MS, this.batchStarted + BATCH_MAX_MS - now));
    this.batchTimer = setTimeout(() => this.flush(), wait);
  }

  private flush() {
    this.batchTimer = undefined;
    const overHttp = this.httpPending;
    this.httpPending = new Set();
    for (const hash of overHttp) {
      // A read already under way is left to finish.
      void this.client?.invalidateQueries(
        { predicate: (query) => query.queryHash === hash }, { cancelRefetch: false },
      );
    }
    const hashes = this.pending;
    this.pending = new Set();
    if (!hashes.size) return;
    if (this.handlers.onUpdates) this.handlers.onUpdates(hashes);
    else for (const hash of hashes) void this.client?.invalidateQueries({ predicate: (q) => q.queryHash === hash });
  }

  private sweep() {
    const cache = this.client?.getQueryCache();
    const now = Date.now();
    for (const hash of [...this.reads.keys()]) if (!cache?.get(hash)) this.reads.delete(hash);
    for (const hash of [...this.httpReaders]) if (!cache?.get(hash)) this.httpReaders.delete(hash);
    for (const entry of [...this.entries.values()]) {
      for (const hash of entry.owners) {
        const query = cache?.get(hash);
        if (!query) {
          entry.owners.delete(hash);
          this.consumed.delete(`${hash}\n${keyOf(entry.path, entry.query)}`);
        }
      }
      const active = [...entry.owners].some((hash) => cache?.get(hash)?.isActive());
      if (active || entry.waiters.length) {
        entry.idleSince = undefined;
      } else if (entry.idleSince === undefined) {
        entry.idleSince = now;
      } else if (now - entry.idleSince >= IDLE_GRACE_MS) {
        this.send({ type: "unsubscribe", id: entry.id });
        this.drop(entry);
      }
    }
  }

  // --- reads ------------------------------------------------------------

  private owners(): string[] {
    if (this.current) return [this.current];
    return [...this.collecting.keys()];
  }

  /** Run a query's function, noting which GETs it reads. */
  track<T>(hash: string, run: () => T | Promise<T>): Promise<T> {
    const keys = new Set<string>();
    this.collecting.set(hash, keys);
    const previous = this.current;
    this.current = hash;
    let result: T | Promise<T>;
    try {
      result = run();
    } catch (error) {
      this.collecting.delete(hash);
      throw error;
    } finally {
      this.current = previous;
    }
    const settle = () => {
      if (this.collecting.get(hash) === keys) this.collecting.delete(hash);
      // A run that read nothing over HTTP leaves the fallback set: the socket
      // keeps it current again.
      if (!this.httpThisRun.delete(hash)) this.httpReaders.delete(hash);
      const before = this.reads.get(hash);
      before?.forEach((key) => { if (!keys.has(key)) this.entries.get(key)?.owners.delete(hash); });
      keys.forEach((key) => this.entries.get(key)?.owners.add(hash));
      this.reads.set(hash, keys);
    };
    return Promise.resolve(result).finally(settle);
  }

  isQueryRead() {
    return this.current !== null || this.collecting.size > 0;
  }

  /** The fetch layer: answer a GET from its subscription, or null for HTTP. */
  read(url: URL): Promise<Response | null> | null {
    if (!this.connected || url.origin !== window.location.origin) return null;
    const owners = this.owners();
    if (!owners.length) return null;
    const query = queryOf(url.searchParams);
    const key = keyOf(url.pathname, query);
    if (this.notLive.has(key)) {
      this.overHttp(owners);
      return null;
    }
    let entry = this.entries.get(key);
    if (!entry) {
      entry = {
        id: `q${this.nextId++}`, path: url.pathname, query, version: 0,
        owners: new Set(), waiters: [], asking: false,
      };
      this.entries.set(key, entry);
      this.byId.set(entry.id, entry);
    }
    for (const owner of owners) this.collecting.get(owner)?.add(key);
    const seen = owners.map((owner) => this.consumed.get(`${owner}\n${key}`) ?? 0);
    const answer = () => {
      owners.forEach((owner) => this.consumed.set(`${owner}\n${key}`, entry.version));
      return this.response(entry);
    };
    // A body this query has not read yet is served as is (an update, or a
    // GET another query already reads). A query asking again for what it
    // already read (an invalidation after a write) asks the server again.
    if (entry.body !== undefined && seen.some((version) => version < entry.version)) {
      return Promise.resolve(answer());
    }
    return new Promise<boolean>((resolve) => {
      const timer = setTimeout(() => {
        // No answer: read over HTTP, and let the next read ask again.
        entry.asking = false;
        resolve(false);
      }, ASK_TIMEOUT_MS);
      entry.waiters.push((answered) => { clearTimeout(timer); resolve(answered); });
      this.ask(entry);
    }).then((answered) => {
      if (answered) return answer();
      this.overHttp(owners);
      return null;
    });
  }

  /** For the query function running now, which reads with a request no
   * subscription carries (a POST that changes nothing): a write refreshes it,
   * as it does a GET read over HTTP. Call it before the function's first
   * `await`. */
  refreshOnChange() {
    if (this.connected) this.overHttp(this.owners());
  }

  private overHttp(owners: string[]) {
    owners.forEach((owner) => {
      this.httpReaders.add(owner);
      this.httpThisRun.add(owner);
    });
  }

  private ask(entry: Entry) {
    if (entry.asking || !this.connected) return;
    entry.asking = true;
    this.send({
      type: "subscribe", id: entry.id, path: entry.path, query: entry.query,
      ...(entry.etag ? { etag: entry.etag } : {}),
    });
  }

  private response(entry: Entry) {
    const status = entry.status ?? 200;
    const empty = entry.body === null || status === 204 || status === 304;
    return new Response(empty ? null : JSON.stringify(entry.body), {
      status, headers: { "content-type": "application/json" },
    });
  }
}

export const liveBridge = new LiveBridge();

/** The QueryClient's default `persister`: names the query a read belongs to. */
export function livePersister<T>(
  queryFn: QueryFunction<T, QueryKey, never>,
  context: QueryFunctionContext<QueryKey, never>,
  query: Query,
): Promise<T> {
  return liveBridge.track(query.queryHash, () => queryFn(context));
}

/** Wrap the HTTP fetch so a query's GET reads its subscription instead. */
export function liveFetch(network: typeof fetch): typeof fetch {
  return (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    if (request.method === "GET" && liveBridge.isQueryRead()) {
      const http = () => network(input, {
        ...init,
        signal: AbortSignal.any([init?.signal ?? request.signal, AbortSignal.timeout(ASK_TIMEOUT_MS)]),
      });
      const answered = liveBridge.read(new URL(request.url));
      return answered ? answered.then((response) => response ?? http()) : http();
    }
    return network(input, init);
  };
}

/** Whether `/live` is open (the polling fallback runs while it is not). */
export function useLiveConnected() {
  return useSyncExternalStore(liveBridge.subscribeState, () => liveBridge.connected);
}
