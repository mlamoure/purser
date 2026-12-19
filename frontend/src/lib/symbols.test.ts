import { describe, expect, it } from "vitest";
import { isTicker } from "./symbols";

describe("isTicker (#1345)", () => {
  it("reads a ticker as one, in any case, and a description as none", () => {
    for (const symbol of ["VTI", "BRK.B", "btc-usd", " SYNTD ", "123456"]) expect(isTicker(symbol), symbol).toBe(true);
    for (const symbol of ["Example Target Retirement 2050 Trust", "UNKNOWN #a1", "-X", "ABCDEFGHIJKLMNOP"]) {
      expect(isTicker(symbol), symbol).toBe(false);
    }
  });
});
