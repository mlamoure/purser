/* A fake `/live` server for tests of the live bridge (#1331).
 *
 * `install()` stubs WebSocket. The server answers `subscribe` with a
 * snapshot (or `unchanged` for a matching ETag) from `bodies`, keyed by path,
 * and `push(path)` sends an `update` to every subscription of that path.
 * `liveGet(path)` reads the way a query's `api.GET` does: through
 * `liveFetch`, falling back to `bodies` over "HTTP" while the socket is shut. */

import { vi } from "vitest";
import { liveFetch } from "../lib/live";

type Frame = Record<string, unknown>;

export class FakeSocket {
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: ((event?: { code?: number }) => void) | null = null;
  onopen: (() => void) | null = null;
  sent: Frame[] = [];
  close = vi.fn();

  constructor(readonly url: URL, private readonly server: FakeLive) {
    server.sockets.push(this);
  }

  send(data: string) {
    const frame = JSON.parse(data) as Frame;
    this.sent.push(frame);
    queueMicrotask(() => this.server.handle(this, frame));
  }

  receive(frame: Frame) {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }
}

export class FakeLive {
  bodies = new Map<string, unknown>();
  sockets: FakeSocket[] = [];
  /** subscription id -> path, per socket */
  subscriptions = new Map<FakeSocket, Map<string, string>>();
  /** HTTP reads made while the socket was shut */
  httpReads: string[] = [];

  install() {
    // eslint-disable-next-line @typescript-eslint/no-this-alias
    const server = this;
    vi.stubGlobal("WebSocket", class extends FakeSocket {
      constructor(url: URL) { super(url, server); }
    });
  }

  get socket(): FakeSocket {
    const socket = this.sockets.at(-1);
    if (!socket) throw new Error("no live socket was opened");
    return socket;
  }

  open() {
    this.socket.receive({ type: "ready", protocol: 1, max_subscriptions: 200, expires_at: null });
  }

  etag(path: string) {
    return `"${JSON.stringify(this.bodies.get(path) ?? null)}"`;
  }

  frame(type: string, id: string, path: string): Frame {
    const known = this.bodies.has(path);
    return { type, id, etag: this.etag(path), status: known ? 200 : 404, body: known ? this.bodies.get(path) : { detail: "Not Found" } };
  }

  handle(socket: FakeSocket, frame: Frame) {
    const subs = this.subscriptions.get(socket) ?? new Map<string, string>();
    this.subscriptions.set(socket, subs);
    const id = String(frame.id);
    if (frame.type === "unsubscribe") {
      subs.delete(id);
      return;
    }
    if (frame.type !== "subscribe") return;
    const path = String(frame.path);
    subs.set(id, path);
    socket.receive(frame.etag === this.etag(path)
      ? { type: "unchanged", id, etag: frame.etag }
      : this.frame("snapshot", id, path));
  }

  /** The server's answer for `path` changed: update its subscribers. */
  push(path: string) {
    for (const [socket, subs] of this.subscriptions) {
      for (const [id, subscribed] of subs) {
        if (subscribed === path) socket.receive(this.frame("update", id, path));
      }
    }
  }

  changed(message: Frame) {
    this.socket.receive({ type: "changed", entities: [], ...message });
  }

  /** Read `path` as a query's `api.GET` would. */
  liveGet = async <T,>(path: string): Promise<T> => {
    const read = liveFetch(async (input) => {
      const url = new URL(input instanceof Request ? input.url : String(input));
      this.httpReads.push(url.pathname);
      return new Response(JSON.stringify(this.bodies.get(url.pathname) ?? null), { status: 200 });
    });
    const response = await read(new Request(new URL(path, window.location.href)));
    return await response.json() as T;
  };
}
