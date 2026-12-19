import { describe, expect, it } from "vitest";
import {
  actorName,
  changeBy,
  createdText,
  createdWords,
  type HistoryActor,
  type HistoryCreated,
} from "./transactionHistory";

const alex = { id: "u-2", name: "alex@example.com", is_you: false };

const person = (over: Partial<HistoryActor> = {}): HistoryActor => ({
  kind: "person",
  is_you: false,
  user: alex,
  token: null,
  ...over,
});

const apiToken = (over: Partial<HistoryActor> = {}): HistoryActor => ({
  kind: "api_token",
  is_you: false,
  user: { id: "u-1", name: "owner@example.com", is_you: true },
  token: { id: "k-1", name: "my-agent", revoked_at: null },
  ...over,
});

const created = (over: Partial<HistoryCreated>): HistoryCreated => ({
  at: "2026-11-27T11:45:00Z",
  source: "person",
  actor: null,
  channel: null,
  feed: null,
  file: null,
  purser: null,
  ...over,
});

const day = (iso: string) => `day(${iso})`;

describe("actorName (#981): words from the response's structure only", () => {
  it.each([
    ["the caller as a person", person({ is_you: true }), "You"],
    ["another person, named", person(), "alex@example.com"],
    ["a person the response does not name", person({ user: null }), "Another person"],
    ["a token of the caller's own the caller may see", apiToken(), "my-agent"],
    [
      "someone else's token the caller may see, with its owner",
      apiToken({ user: alex }),
      "my-agent (alex@example.com's)",
    ],
    [
      "a token it may not, its owner named",
      apiToken({ token: null, user: alex }),
      "An API token of alex@example.com's",
    ],
    ["a token and owner it may not see", apiToken({ token: null, user: null }), "Another person's API token"],
    ["Purser", { kind: "purser", is_you: false, user: null, token: null } as HistoryActor, "Purser"],
  ])("names %s", (_, actor, words) => {
    expect(actorName(actor)).toBe(words);
  });
});

describe("changeBy (#981)", () => {
  it.each([
    [person({ is_you: true }), "ui", "You", "Purser UI"],
    [apiToken(), "mcp", "my-agent", "API token · via MCP"],
    [apiToken(), "rest", "my-agent", "API token · via the REST API"],
    [apiToken({ token: null, user: alex }), "mcp", "An API token of alex@example.com's", "via MCP"],
    [{ kind: "purser", is_you: false, user: null, token: null } as HistoryActor, null, "Purser", null],
  ] as const)("reads %o over %s", (actor, channel, who, how) => {
    expect(changeBy({ actor, channel })).toEqual({ who, how });
  });
});

describe("createdWords (#981)", () => {
  it("says the maker is not known when the server could not trace the first row (#1003)", () => {
    expect(createdWords(null, day)).toEqual({
      icon: "unknown",
      who: "Not known",
      how: "Corrected more times than its history follows back",
      at: null,
      whenPrefix: null,
    });
  });

  it("names a browser sign-in", () => {
    expect(createdWords(created({ actor: person({ is_you: true }), channel: "ui" }), day)).toEqual({
      icon: "person",
      who: "You",
      how: "Signed in to the Purser UI",
      at: "2026-11-27T11:45:00Z",
      whenPrefix: null,
    });
  });

  it("names a token, and says when it was revoked and how it came in", () => {
    const live = createdWords(created({ source: "api_token", actor: apiToken(), channel: "mcp" }), day);
    expect([live.icon, live.who, live.how]).toEqual(["token", "my-agent", "API token · via MCP"]);
    const revoked = createdWords(
      created({
        source: "api_token",
        actor: apiToken({ token: { id: "k-1", name: "budget-script", revoked_at: "2026-11-12T15:00:00Z" } }),
        channel: "rest",
      }),
      day,
    );
    expect(revoked.how).toBe("API token, revoked day(2026-11-12T15:00:00Z) · via the REST API");
  });

  it("names a token the caller may not see by its owner, and leaves the channel out when retention took it", () => {
    const words = createdWords(created({ source: "api_token", actor: apiToken({ token: null, user: alex }), channel: null }), day);
    expect([words.who, words.how]).toEqual(["An API token of alex@example.com's", null]);
  });

  it("names the bank feed's connection and provider, and when it synced", () => {
    const words = createdWords(
      created({
        source: "bank_feed",
        feed: { provider: "simplefin", connection: "Example Bank", synced_at: "2026-11-27T06:45:00Z" },
      }),
      day,
    );
    expect(words).toEqual({
      icon: "bank",
      who: "From the bank feed",
      how: "Example Bank · SimpleFIN",
      at: "2026-11-27T06:45:00Z",
      whenPrefix: "Synced",
    });
    const unnamed = createdWords(
      created({ source: "bank_feed", feed: { provider: "plaid", connection: null, synced_at: "2026-11-27T06:45:00Z" } }),
      day,
    );
    expect(unnamed.how).toBe("Plaid");
  });

  it("names a file import's format and who imported it", () => {
    const words = createdWords(
      created({
        source: "file_import",
        actor: person({ is_you: true }),
        file: { format: "qif", imported_at: "2026-10-03T10:12:00Z" },
      }),
      day,
    );
    expect([words.icon, words.who, words.how, words.at]).toEqual([
      "file",
      "From a file import",
      "QIF · imported by You",
      "2026-10-03T10:12:00Z",
    ]);
  });

  it("names what Purser made, with the server's label", () => {
    const words = createdWords(
      created({ source: "purser", purser: { kind: "reconciliation_adjustment", label: "Reconciliation adjustment" } }),
      day,
    );
    expect([words.icon, words.who, words.how]).toEqual(["purser", "Purser", "Reconciliation adjustment"]);
  });
});

describe("createdText (decision 413)", () => {
  it("names the row's text by where it came from", () => {
    expect(createdText(created({ source: "bank_feed", bank_text: "FUEL STOP 1234" }))).toEqual({
      label: "Bank text",
      text: "FUEL STOP 1234",
    });
    expect(createdText(created({ source: "file_import", bank_text: "Corner Grocer / snacks" }))?.label).toBe(
      "Imported text",
    );
    expect(createdText(created({ source: "person", bank_text: "Old note" }))?.label).toBe("Text entered");
  });

  it("shows nothing for a row with no text or one Purser made", () => {
    expect(createdText(created({ source: "bank_feed", bank_text: null }))).toBeNull();
    expect(createdText(created({ source: "purser", bank_text: "Transfer" }))).toBeNull();
    expect(createdText(null)).toBeNull();
  });
});
