import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { FakeLive } from "../test/live";
import { liveBridge, liveFetch, livePersister } from "./live";

let live: FakeLive;
let client: QueryClient;
const unsubscribers: (() => void)[] = [];

beforeEach(() => {
  vi.useFakeTimers();
  live = new FakeLive();
  live.install();
  client = new QueryClient({ defaultOptions: { queries: { retry: false, persister: livePersister } } });
});

afterEach(() => {
  unsubscribers.splice(0).forEach((stop) => stop());
  client.clear();
  vi.useRealTimers();
});

const tick = (ms = 0) => vi.advanceTimersByTimeAsync(ms);

/** An observed query reading `paths` the way a page's query does. */
function observe(key: string, paths: string[], after?: () => Promise<unknown>) {
  const run = vi.fn(async () => {
    const first = await Promise.all(paths.map((path) => live.liveGet(path)));
    return after ? [...first, await after()] : first;
  });
  const observer = new QueryObserver(client, { queryKey: [key], queryFn: run });
  unsubscribers.push(observer.subscribe(() => {}));
  return { run, observer };
}

async function connect() {
  liveBridge.start(client, {});
  await tick(1);
  live.open();
  await tick(1);
}

it("reads over HTTP until the socket is ready, then subscribes the query's GETs", async () => {
  live.bodies.set("/accounts", [{ id: "a" }]);
  liveBridge.start(client, {});
  const { run, observer } = observe("accounts", ["/accounts"]);
  await tick(1);
  expect(live.httpReads).toEqual(["/accounts"]);
  expect(live.socket.url.pathname).toBe("/live");
  expect(live.socket.url.search).toBe("");

  live.open();
  await client.invalidateQueries();
  await tick(1);
  expect(live.httpReads).toEqual(["/accounts"]);
  expect(live.socket.sent).toEqual([{ type: "subscribe", id: "q1", path: "/accounts", query: {} }]);
  expect(run).toHaveBeenCalledTimes(2);

  // An update re-runs the query from the pushed body: no request at all.
  live.bodies.set("/accounts", [{ id: "a" }, { id: "b" }]);
  live.push("/accounts");
  await tick(50);
  expect(run).toHaveBeenCalledTimes(3);
  expect(observer.getCurrentResult().data).toEqual([[{ id: "a" }, { id: "b" }]]);
  expect(live.socket.sent).toHaveLength(1);
  expect(live.httpReads).toHaveLength(1);
});

it("asks again with the last ETag when a query is invalidated, and shares one subscription", async () => {
  live.bodies.set("/budgets", []);
  await connect();
  const first = observe("first", ["/budgets"]);
  await tick(1);
  const second = observe("second", ["/budgets"]);
  await tick(1);
  // The second query reads the body the first one's subscription holds.
  expect(live.socket.sent).toHaveLength(1);
  expect(second.run).toHaveBeenCalledTimes(1);

  await client.invalidateQueries({ queryKey: ["first"] });
  await tick(1);
  expect(live.socket.sent.at(-1)).toEqual({
    type: "subscribe", id: "q1", path: "/budgets", query: {}, etag: live.etag("/budgets"),
  });
  expect(first.run).toHaveBeenCalledTimes(2);
  expect(first.observer.getCurrentResult().data).toEqual([[]]);
});

it("attributes a GET made after an await to the query still fetching", async () => {
  live.bodies.set("/accounts", [1]);
  live.bodies.set("/accounts/a/balance", { balance: "1.00" });
  await connect();
  const { run } = observe("detail", ["/accounts"], () => live.liveGet("/accounts/a/balance"));
  await tick(1);
  live.bodies.set("/accounts/a/balance", { balance: "2.00" });
  live.push("/accounts/a/balance");
  await tick(50);
  expect(run).toHaveBeenCalledTimes(2);
});

it.each(["not_live", "too_large"])("falls back to HTTP after %s, and remembers it", async (code) => {
  await connect();
  live.handle = (socket, frame) => {
    if (frame.type === "subscribe") socket.receive({ type: "error", id: frame.id, code });
  };
  const { run } = observe("export", ["/audit/export"]);
  await tick(1);
  observe("export-again", ["/audit/export"]);
  await tick(1);
  expect(live.httpReads).toEqual(["/audit/export", "/audit/export"]);
  expect(live.socket.sent).toHaveLength(1);
  // Read over HTTP, refreshed by a write's row notice.
  live.changed({ bulk: true });
  await tick(50);
  expect(run).toHaveBeenCalledTimes(2);
  // Another query string of the same path is still asked for on the socket.
  observe("export-other", ["/audit/export?limit=5"]);
  await tick(1);
  expect(live.socket.sent).toHaveLength(2);
});

it("refreshes a query that reads with a POST on each row notice, when it asks for that", async () => {
  await connect();
  const run = vi.fn(async () => {
    liveBridge.refreshOnChange();
    return "a total";
  });
  const observer = new QueryObserver(client, { queryKey: ["totals"], queryFn: run });
  unsubscribers.push(observer.subscribe(() => {}));
  await tick(1);
  live.changed({ entities: [{ type: "transaction", id: "t-1" }] });
  await tick(50);
  expect(run).toHaveBeenCalledTimes(2);
  live.changed({ bulk: true });
  await tick(50);
  expect(run).toHaveBeenCalledTimes(3);
});

it("re-subscribes with ETags after a reconnect and on a refetch notice", async () => {
  live.bodies.set("/accounts", [1]);
  await connect();
  observe("accounts", ["/accounts"]);
  await tick(1);
  live.socket.onclose?.({ code: 1012 });
  await tick(1_001);
  expect(live.sockets).toHaveLength(2);
  live.open();
  await tick(1);
  expect(live.socket.sent[0]).toEqual({
    type: "subscribe", id: "q1", path: "/accounts", query: {}, etag: live.etag("/accounts"),
  });
  live.socket.receive({ type: "refetch", ids: ["q1"] });
  await tick(1);
  expect(live.socket.sent).toHaveLength(2);
});

it("unsubscribes once no active query reads a subscription", async () => {
  live.bodies.set("/accounts", [1]);
  await connect();
  observe("accounts", ["/accounts"]);
  await tick(1);
  unsubscribers.splice(0).forEach((stop) => stop());
  await tick(20_000);
  expect(live.socket.sent.at(-1)).toEqual({ type: "unsubscribe", id: "q1" });
});

it("hands row notices and update bursts to the provider", async () => {
  live.bodies.set("/accounts", [1]);
  live.bodies.set("/budgets", [2]);
  const onChanged = vi.fn();
  const onUpdates = vi.fn();
  liveBridge.start(client, { onChanged, onUpdates });
  await tick(1);
  live.open();
  await tick(1);
  observe("accounts", ["/accounts"]);
  observe("budgets", ["/budgets"]);
  await tick(1);
  live.changed({ entities: [{ type: "account", id: "a" }], request_ids: ["r"] });
  expect(onChanged).toHaveBeenCalledWith({
    type: "changed", entities: [{ type: "account", id: "a" }], request_ids: ["r"], token_id: undefined,
  });
  live.bodies.set("/accounts", [3]);
  live.bodies.set("/budgets", [4]);
  live.push("/accounts");
  await tick(10);
  live.push("/budgets");
  await tick(50);
  expect(onUpdates).toHaveBeenCalledTimes(1);
  expect([...onUpdates.mock.calls[0][0]]).toHaveLength(2);
});

it("reads over HTTP when an answer does not come, and asks again next time", async () => {
  live.bodies.set("/accounts", [1]);
  await connect();
  live.handle = () => {};
  const { run } = observe("accounts", ["/accounts"]);
  await tick(15_001);
  expect(run).toHaveBeenCalledTimes(1);
  expect(live.httpReads).toEqual(["/accounts"]);
  // The server stays silent, so this read waits again: do not await it.
  void client.invalidateQueries();
  await tick(1);
  expect(live.socket.sent.filter((frame) => frame.type === "subscribe")).toHaveLength(2);
  await tick(15_001);
});

it("waits for a tab closed for a newer one to be looked at, then reconnects slowly", async () => {
  await connect();
  live.socket.onclose?.({ code: 4429 });
  await tick(120_000);
  expect(live.sockets).toHaveLength(1);
  expect(liveBridge.connected).toBe(false);
  window.dispatchEvent(new Event("focus"));
  await tick(29_000);
  expect(live.sockets).toHaveLength(1);
  await tick(1_001);
  expect(live.sockets).toHaveLength(2);
  // Evicted again: the next wait is longer.
  live.open();
  await tick(1);
  live.socket.onclose?.({ code: 4429 });
  window.dispatchEvent(new Event("focus"));
  await tick(30_001);
  expect(live.sockets).toHaveLength(2);
  await tick(30_000);
  expect(live.sockets).toHaveLength(3);
});

it("refreshes HTTP-only reads in the update batch, without cancelling one under way", async () => {
  live.bodies.set("/accounts", [1]);
  await connect();
  const answer = live.handle.bind(live);
  live.handle = () => {};
  const { run } = observe("accounts", ["/accounts"]);
  await tick(15_001);
  expect(live.httpReads).toEqual(["/accounts"]);
  live.handle = answer;
  const invalidate = vi.spyOn(client, "invalidateQueries");
  live.changed({ bulk: true });
  live.changed({ bulk: true });
  expect(invalidate).not.toHaveBeenCalled();
  await tick(50);
  expect(invalidate).toHaveBeenCalledTimes(1);
  expect(invalidate.mock.calls[0][1]).toEqual({ cancelRefetch: false });
  expect(run).toHaveBeenCalledTimes(2);
  // The socket answered that refresh: row notices no longer refetch it.
  expect(live.httpReads).toEqual(["/accounts"]);
  invalidate.mockClear();
  live.changed({ bulk: true });
  await tick(50);
  expect(invalidate).not.toHaveBeenCalled();
});

it("asks over HTTP when the socket's own session ended, never taking its 401 for the browser's", async () => {
  // A password change replaces this browser's cookie; the socket still open is
  // the old session's until the server closes it (#1556).
  live.bodies.set("/auth/me", { user: "pat" });
  await connect();
  const me = observe("me", ["/auth/me"]);
  await tick(1);
  vi.spyOn(live, "handle").mockImplementation((socket, frame) => {
    socket.receive({
      type: "snapshot", id: String(frame.id), etag: "refused", status: 401,
      body: { detail: "invalid or expired credentials" },
    });
  });
  await client.invalidateQueries();
  await tick(1);
  expect(live.httpReads).toEqual(["/auth/me"]);
  expect(me.observer.getCurrentResult().data).toEqual([{ user: "pat" }]);
});

it("replaces a silent socket without waiting for a close event", async () => {
  await connect();
  const silent = live.socket;
  live.handle = () => {};
  await tick(29_000);
  live.changed({ bulk: true });
  await tick(29_000);
  expect(silent.sent).toHaveLength(0);
  await tick(1_001);
  expect(silent.sent).toEqual([{ type: "subscribe", id: "probe", path: "/_live_probe", query: {} }]);
  await tick(9_990);
  expect(liveBridge.connected).toBe(true);
  await tick(10);
  expect(silent.close).toHaveBeenCalledOnce();
  expect(liveBridge.connected).toBe(false);
  await tick(1_001);
  expect(live.sockets).toHaveLength(2);
  silent.receive({ type: "ready" });
  expect(liveBridge.connected).toBe(false);
  live.open();
  silent.onclose?.();
  expect(liveBridge.connected).toBe(true);
});

it("takes a refused probe as proof the server is answering", async () => {
  await connect();
  live.handle = (socket, frame) => socket.receive({ type: "error", id: frame.id, code: "not_found" });
  await tick(70_000);
  expect(live.socket.sent).toHaveLength(2);
  expect(live.sockets).toHaveLength(1);
  expect(liveBridge.connected).toBe(true);
});

it("retries when a connection never becomes ready", async () => {
  liveBridge.start(client, {});
  await tick(11_001);
  expect(live.sockets[0].close).toHaveBeenCalledOnce();
  expect(live.sockets).toHaveLength(2);
  liveBridge.stop();
  await tick(60_000);
  expect(live.sockets).toHaveLength(2);
});

it("bounds HTTP page reads both offline and after an unanswered subscription", async () => {
  const deadline = new AbortController();
  const timeout = vi.spyOn(AbortSignal, "timeout").mockReturnValue(deadline.signal);
  const network = vi.fn<typeof fetch>().mockResolvedValue(new Response());
  const read = liveFetch(network);
  const url = new URL("/accounts", location.href);
  const caller = new AbortController();
  await liveBridge.track("accounts", () => read(url, { signal: caller.signal }));
  expect(timeout).toHaveBeenCalledWith(15_000);
  caller.abort();
  expect(network.mock.calls[0][1]?.signal?.aborted).toBe(true);
  await connect();
  live.handle = () => {};
  const pending = liveBridge.track("accounts", () => read(url));
  await tick(15_001);
  await pending;
  expect(timeout).toHaveBeenCalledTimes(2);
  expect(network.mock.calls[1][1]?.signal?.aborted).toBe(false);
  deadline.abort();
  expect(network.mock.calls[1][1]?.signal?.aborted).toBe(true);
  await read(url, { method: "POST" });
  expect(timeout).toHaveBeenCalledTimes(2);
  timeout.mockRestore();
});
