import { describe, expect, it } from "vitest";
import { STATUS_QUERY, expectedRowView, isHandEntry, statusFromParam, statusToParam } from "./registerViews";

describe("register views (#1186, decision 229)", () => {
  it("sends each view's own status values", () => {
    expect(STATUS_QUERY).toEqual({
      all: ["pending", "posted", "unmatched"],
      pending: ["pending"],
      posted: ["posted"],
      unmatched: ["unmatched"],
      upcoming: ["upcoming"],
    });
  });

  it("reads the address, links made before the views included", () => {
    expect(statusFromParam(null)).toBe("all");
    expect(statusFromParam("nonsense")).toBe("all");
    expect(statusFromParam("pending")).toBe("pending");
    expect(statusFromParam("posted")).toBe("posted");
    expect(statusFromParam("unmatched")).toBe("unmatched");
    expect(statusFromParam("upcoming")).toBe("upcoming");
    expect(statusFromParam("expected")).toBe("upcoming");
    expect(statusFromParam("hand_entered")).toBe("unmatched");
  });

  it("writes no status for All activity, else the API's own value", () => {
    expect(statusToParam("all")).toBe("");
    expect(statusToParam("upcoming")).toBe("upcoming");
    expect(statusToParam("unmatched")).toBe("unmatched");
  });

  it("places an expected row in the view that lists it", () => {
    const entry = { status: "expected", schedule_id: null, origin: "human", date: "2026-11-17" };
    expect(isHandEntry(entry)).toBe(true);
    // Dated today or earlier, an entry made by hand waits for the bank.
    expect(expectedRowView(entry, "2026-11-17")).toBe("unmatched");
    expect(expectedRowView({ ...entry, date: "2026-11-10" }, "2026-11-17")).toBe("unmatched");
    // Dated ahead it is a plan, like a schedule's occurrence or a file import's uncleared row.
    expect(expectedRowView({ ...entry, date: "2026-11-18" }, "2026-11-17")).toBe("upcoming");
    expect(expectedRowView({ ...entry, schedule_id: "s-1", origin: "rule" }, "2026-11-17")).toBe("upcoming");
    expect(expectedRowView({ ...entry, origin: "import" }, "2026-11-17")).toBe("upcoming");
  });
});
