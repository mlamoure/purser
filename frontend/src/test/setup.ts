/* Runs before every test file (vitest.config.ts → setupFiles). */

import "@testing-library/jest-dom/vitest";
import { cleanup, configure } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";
import { liveBridge } from "../lib/live";
import { mockApi, ok, resetApiMock } from "./api";
import { attentionSummaryOut, categorizeStatus } from "./fixtures";

// A findBy*/waitFor gives up after 3 s, not Testing Library's 1 s (#1386):
// under CPU load (two suites at once, a shared CI runner) a page that renders
// in well under a second idle can take longer, and the default failed tests
// at random. vitest.config.ts raises the per-test limit to match.
configure({ asyncUtilTimeout: 3000 });

// A fired event has no real pointer behind it, which jsdom refuses to capture.
Element.prototype.setPointerCapture = () => {};

// Swap the API client for the route-table mock in ./api in EVERY test file;
// the module's other exports (errorDetail, setOnUnauthorized) stay real.
vi.mock("../lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/api")>()),
  api: (await import("./api")).apiMock,
}));

// GET /clock is read by nearly every page (#540): the household time zone
// formats every timestamp. Each test starts with this default — UTC, so
// expected timestamps do not depend on the machine's zone — and a test
// routes its own /clock to override it (mockApi replaces the key).
export const DEFAULT_CLOCK = { ledger_today: "2026-11-17", timezone: "UTC" };
// GET /attention/summary backs the main navigation's Needs attention count
// on every page (#750): nothing needs attention unless a test routes its own.
// GET /categorize/status decides whether the registers and the selection
// page offer to send rows to the AI for categorization (#776, #1046): AI
// categorization is off unless a test routes its own.
// GET /payees completes a payee as it is typed in every form (#1591): the
// ledger has none unless a test routes its own.
// GET /tags fills the Tags fields, the Transactions page's tag filter and a
// row's tag descriptions (#1728): there are none unless a test routes its own.
beforeEach(() => {
  // AppShell connects only in the browser. Tests can drive their own socket.
  vi.stubGlobal("WebSocket", class {
    close() {}
  });
  mockApi({
    "GET /clock": ok(DEFAULT_CLOCK),
    "GET /agent-requests/summary": ok({
      queued: 0, claimed: 0, answered_unseen: 0,
      agent: { state: "never", name: "Agent", icon_url: null, last_heard_at: null, token_name: null },
    }),
    "GET /config/agent-ui": ok({
      agent_ui_enabled: true, agent_ui_name: "", agent_ui_icon: null, agent_ui_expire_days: 7,
      public_url: "https://purser.example.com",
    }),
    "GET /agent-requests/questions": ok({}),
    "GET /attention/summary": ok(attentionSummaryOut()),
    "GET /categorize/status": ok(categorizeStatus()),
    "GET /payees": ok({ items: [] }),
    "GET /tags": ok([]),
  });
});

afterEach(() => {
  // Unmount explicitly: Testing Library only auto-cleans when the test
  // runner's globals are enabled, and this config keeps them off.
  cleanup();
  liveBridge.stop();
  vi.unstubAllGlobals();
  // What one test chose to remember on the device is not the next one's default.
  window.localStorage.clear();
  const missed = resetApiMock();
  if (missed.length > 0) {
    throw new Error(`API calls without a mockApi() route: ${missed.join(", ")}`);
  }
});
