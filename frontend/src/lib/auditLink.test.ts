import { describe, expect, it } from "vitest";
import { auditRequestLink } from "./auditLink";

describe("auditRequestLink", () => {
  it("names only the request: the page widens its own defaults for it (#990)", () => {
    expect(auditRequestLink("req-1")).toBe("/settings/audit?request_id=req-1");
  });
});
