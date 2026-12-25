import createClient, { type Middleware } from "openapi-fetch";
import type { paths } from "../api/schema";
import { limitConcurrency } from "./limitFetch";
import { liveFetch } from "./live";

/** Requests the app keeps in flight at once (#941): well under what the
 * server's database pool can serve, whatever the browser or a proxy allows. */
const MAX_REQUESTS_IN_FLIGHT = 4;

// The SPA consumes the SAME public REST API agents use (session cookie auth).
// While /live is open, a query's GET reads its subscription instead (#1331);
// those reads take no HTTP slot.
export const api = createClient<paths>({
  baseUrl: "/",
  credentials: "include",
  fetch: liveFetch(limitConcurrency((...args) => globalThis.fetch(...args), MAX_REQUESTS_IN_FLIGHT)),
});

// Mid-session expiry (#220): when any request 401s, notify the app shell so
// it can invalidate the "me" query and fall back to the login gate — without
// this, an expired session renders as a generic error on whatever page the
// user happens to be on. /auth/* is excluded: the initial /auth/me probe and
// a wrong password on /auth/login 401 by design.
let onUnauthorized: (() => void) | null = null;

export function setOnUnauthorized(handler: (() => void) | null): void {
  onUnauthorized = handler;
}

/** The session ended outside a request (the live socket closed with 4401). */
export function notifyUnauthorized(): void {
  onUnauthorized?.();
}

const unauthorizedMiddleware: Middleware = {
  onResponse({ request, response }) {
    if (response.status === 401 && !new URL(request.url).pathname.startsWith("/auth/")) {
      onUnauthorized?.();
    }
    return undefined;
  },
};

api.use(unauthorizedMiddleware);

export function errorDetail(error: unknown): string {
  if (error && typeof error === "object" && "detail" in error) {
    const detail = (error as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
    // A refusal with a code and ids beside its sentence: a person reads the sentence.
    if (detail && typeof detail === "object" && "message" in detail && typeof detail.message === "string")
      return detail.message;
    return JSON.stringify(detail);
  }
  return "request failed";
}
