import type { AgentSummary, AgentUiClient } from "./AgentProvider";
import type { AgentSettings, SendRequest } from "./types";

// The component tests exercise the saved icon without fetching a file.
export const MOCK_MATERIAL_ICON = "data:image/svg+xml," + encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="m4 6 6 6-6 6 1.5 1.5L13 12 5.5 4.5zM12 18h8v2h-8z"/></svg>',
);

/** In-memory transport for component interaction tests. */
export function createMockAgentUi({
  state = "never",
  queued: initialQueued = 0,
  claimed = 0,
  answeredUnseen = 0,
  ...initialSettings
}: Partial<AgentSettings> & Omit<Partial<AgentSummary>, "agent"> & {
  state?: AgentSummary["agent"]["state"];
} = {}): AgentUiClient {
  let settings: AgentSettings = {
    enabled: true,
    customName: "",
    icon: null,
    expireDays: 7,
    ...initialSettings,
  };
  let queued = initialQueued;
  const lastHeardAt = state === "never" ? null : new Date(Date.now() - (state === "connected" ? 0 : 3600_000)).toISOString();
  const requests = new Map<string, SendRequest>();

  return {
    async getSummary() {
      return {
        queued,
        claimed,
        answeredUnseen,
        agent: {
          state,
          name: settings.customName.trim() || "Agent",
          iconUrl: settings.icon ? MOCK_MATERIAL_ICON : null,
          lastHeardAt,
          tokenName: state === "never" ? null : "my-agent",
        },
      };
    },
    async getSettings() {
      return settings;
    },
    async send(request) {
      const id = crypto.randomUUID();
      requests.set(id, request);
      queued += 1;
      return { id };
    },
    async clear() {
      requests.clear();
      queued = 0;
    },
    async getQuestions() {
      return {
        figure: { question: ["How is this figure worked out?", "Which holdings helped most and which hurt?"], change: [] },
        lot: { question: ["When does this lot turn long-term?"], change: ["Correct this lot's cost basis."] },
        many: { question: ["Compare these.", "Which did better over the period, and why?"], change: [] },
      };
    },
    async save(changes) {
      if (changes.icon && !["smart_toy", "terminal", "memory", "psychology", "rocket_launch"].includes(changes.icon)) {
        throw new Error(`No Material icon is named '${changes.icon}'`);
      }
      settings = { ...settings, ...changes };
    },
  };
}
