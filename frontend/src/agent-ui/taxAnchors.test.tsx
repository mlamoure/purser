import { describe, expect, it } from "vitest";
import { targetPath } from "./AgentChip";
import { saleAnchor, sellEstimateAnchor, taxAnchor, unsoldHoldingAnchor } from "./taxAnchors";
import { questionKey, startingQuestions } from "./types";

describe("the Tax tab's kinds (#1346)", () => {
  it("carries the scope and the year, and the table's view", () => {
    expect(taxAnchor({ group: "brokerage" }, 2025)).toEqual({ kind: "tax_summary", group: "brokerage", year: 2025 });
    expect(taxAnchor({ account: "a-1" }, 2026, "unsold_table", "losses"))
      .toEqual({ kind: "tax_summary", account_id: "a-1", year: 2026, part: "unsold_table", view: "losses" });
  });

  it("scopes a holding row to its own account, never the page's group", () => {
    expect(unsoldHoldingAnchor("a-2", "VTI", 2026))
      .toEqual({ kind: "tax_summary", account_id: "a-2", year: 2026, part: "unsold_holding", symbol: "VTI" });
  });

  it("names a sale by its disposition, else by its sell event", () => {
    expect(saleAnchor({ disposition_id: "d-1", event_id: "e-1" }, 2026))
      .toEqual({ kind: "sale", disposition_id: "d-1", year: 2026 });
    expect(saleAnchor({ disposition_id: null, event_id: "e-2" }, 2025))
      .toEqual({ kind: "sale", event_id: "e-2", year: 2025 });
  });

  it("serves a part and a sale with no lot their own starting questions, else the kind's", () => {
    expect(questionKey(taxAnchor({}, 2026, "losses"))).toBe("tax_summary.losses");
    expect(questionKey(taxAnchor({}, 2026))).toBe("tax_summary");
    expect(questionKey(saleAnchor({ disposition_id: null, event_id: "e-2" }, 2026))).toBe("sale.no_lot");
    const all = {
      tax_summary: { question: ["What should I do before year end?"], change: ["Bring my lots up to date from the broker."] },
      "tax_summary.losses": { question: ["Which losses could I use?"], change: [] },
      sale: { question: ["Does this match my 1099-B?"], change: ["Reverse this sale."] },
    };
    const one = (anchor: Parameters<typeof questionKey>[0]) => [{ anchor, label: "Picked" }];
    expect(startingQuestions(all, { mode: "question", items: one(taxAnchor({}, 2026, "losses")) }))
      .toEqual(["Which losses could I use?"]);
    // No file for the income tile: the kind's.
    expect(startingQuestions(all, { mode: "question", items: one(taxAnchor({}, 2026, "income")) }))
      .toEqual(["What should I do before year end?"]);
    expect(startingQuestions(all, { mode: "change", items: one(saleAnchor({ disposition_id: "d-1", event_id: "e" }, 2026)) }))
      .toEqual(["Reverse this sale."]);
  });

  it("names a sale scenario by its position, shares and method or lots (#1347)", () => {
    expect(sellEstimateAnchor("p-1", "15", { method: "hifo" }))
      .toEqual({ kind: "sell_estimate", position_id: "p-1", quantity: "15", method: "hifo" });
    expect(sellEstimateAnchor("p-1", "3", { lots: [{ lot_id: "unallocated", quantity: "3" }] }))
      .toEqual({ kind: "sell_estimate", position_id: "p-1", quantity: "3", lots: [{ lot_id: "unallocated", quantity: "3" }] });
    expect(questionKey(sellEstimateAnchor("p-1", "1", { method: "fifo" }))).toBe("sell_estimate");
  });

  it("opens a cited Tax pick on the Tax tab in its year", async () => {
    const signal = new AbortController().signal;
    expect(await targetPath(taxAnchor({ group: "brokerage" }, 2025, "sold"), signal)).toBe("/investments?tab=tax&year=2025");
    expect(await targetPath(unsoldHoldingAnchor("a-1", "VTI", 2026), signal)).toBe("/accounts/a-1?tab=tax&year=2026");
    expect(await targetPath(saleAnchor({ disposition_id: "d-1", event_id: "e" }, 2024), signal))
      .toBe("/investments?tab=tax&year=2024");
  });
});
