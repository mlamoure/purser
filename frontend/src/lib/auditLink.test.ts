import { describe, expect, it } from "vitest";
import { auditRequestLink } from "./auditLink";

describe("auditRequestLink", () => {
  it("opens the technical view over all time, narrowed to the request", () => {
    const href = auditRequestLink("req-1", new Date("2026-11-30T12:00:00.000Z"));
    const [path, query] = href.split("?");
    expect(path).toBe("/settings/audit");
    expect(Object.fromEntries(new URLSearchParams(query))).toEqual({
      view: "technical",
      request_id: "req-1",
      since: "1970-01-01T00:00:00.000Z",
      until: "2026-11-30T12:00:00.000Z",
    });
  });
});
